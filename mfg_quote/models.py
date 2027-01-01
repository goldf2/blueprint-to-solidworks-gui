"""Strict Pydantic v2 domain models for process planning, costing, review, validation, and scheduling."""

from __future__ import annotations

import functools
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Literal, Mapping, Optional, Type, TypeVar
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError, field_validator, model_validator

import mfg_quote
from mfg_quote import (
    ALL_STEP_WORKCENTERS,
    WORKCENTER_ORDER,
)

ReviewStatus = Literal["待复审", "已复审", "已调整", "存疑待核"]
StepType = Literal["inhouse", "subcontract_ht", "subcontract_sf"]
MaterialCategory = Literal["钢件", "铸铁件", "型材件", "有色金属", "焊接辅料"]
TreatmentKind = Literal["heat_treat", "surface_treat"]

MATERIAL_CATEGORY_ORDER: tuple[str, ...] = (
    "钢件",
    "铸铁件",
    "型材件",
    "有色金属",
    "焊接辅料",
)

_KEYWORD_SPLIT_RE = re.compile(r"[,，;；]+")
_INVALID_CODE_PATH_CHARS = frozenset('/\\:*?"<>|\x00')
_CatalogModelT = TypeVar("_CatalogModelT", bound=BaseModel)


def default_equipment_image_relpath(code: str) -> str:
    """Return POSIX relative path to bundled equipment studio photo if present, else ''."""
    raw = str(code or "").strip()
    if (
        not raw
        or raw in (".", "..")
        or ".." in raw
        or any(ch in raw for ch in _INVALID_CODE_PATH_CHARS)
        or Path(raw).name != raw
    ):
        return ""
    equip_dir = mfg_quote.EQUIPMENT_ASSETS_DIR
    base_resolved = equip_dir.resolve()
    for ext in (".jpg", ".png", ".webp"):
        candidate = equip_dir / f"{raw}{ext}"
        try:
            if candidate.is_file() and candidate.resolve().parent == base_resolved:
                return f"assets/equipment/{raw}{ext}"
        except OSError:
            continue
    return ""


def _normalize_keywords(value: object) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    tokens = [tok.strip() for tok in _KEYWORD_SPLIT_RE.split(raw) if tok.strip()]
    return ",".join(dict.fromkeys(tokens))


@functools.lru_cache(maxsize=256)
def _split_keywords_cached(keywords: str) -> tuple[str, ...]:
    if not keywords:
        return ()
    return tuple(tok.strip() for tok in _KEYWORD_SPLIT_RE.split(keywords) if tok.strip())


def _split_keywords(keywords: str) -> List[str]:
    return list(_split_keywords_cached(keywords))


@functools.lru_cache(maxsize=512)
def _compile_token_regex(tok: str) -> re.Pattern[str]:
    prefix = r"(?<![A-Za-z0-9])" if (tok[0].isascii() and tok[0].isalnum()) else ""
    suffix = r"(?![A-Za-z0-9])" if (tok[-1].isascii() and tok[-1].isalnum()) else ""
    return re.compile(f"{prefix}{re.escape(tok)}{suffix}", flags=re.IGNORECASE)


def _token_matches(token: str, text: str) -> bool:
    """Match token inside text with ASCII alphanumeric boundary checks to prevent false collisions (e.g. 45 vs QT450)."""
    tok = token.strip()
    if not tok or not text:
        return False
    return _compile_token_regex(tok).search(text) is not None


class EquipmentPreset(BaseModel):
    """Named shop-floor machine tool with a unified hourly rate and optional equipment image."""

    model_config = ConfigDict(validate_assignment=True)

    code: str = Field(description="Unique non-empty equipment code (e.g. EQ-VMC850).")
    name: str = Field(description="Display name of the machine tool.")
    workcenter: str = Field(description="Parent workshop workcenter in WORKCENTER_ORDER.")
    hourly_rate: float = Field(ge=0.0, description="Machine-hour rate in RMB/h.")
    notes: str = Field(default="", description="Practical usage scope and parameter notes.")
    image_path: Optional[str] = Field(
        default=None,
        description="Relative or absolute path to equipment image; empty string means explicitly cleared.",
    )

    @field_validator("code", mode="before")
    @classmethod
    def validate_code(cls, value: object) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("设备编码不能为空")
        return text

    @field_validator("name", mode="before")
    @classmethod
    def validate_name(cls, value: object) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("设备名称不能为空")
        return text

    @field_validator("workcenter", mode="before")
    @classmethod
    def validate_workcenter(cls, value: object) -> str:
        text = str(value or "").strip()
        if text not in WORKCENTER_ORDER:
            raise ValueError(f"所属工种无效: {text!r}，必须属于 {list(WORKCENTER_ORDER)}")
        return text

    @field_validator("notes", mode="before")
    @classmethod
    def normalize_notes(cls, value: object) -> str:
        return str(value or "").strip()

    @field_validator("image_path", mode="before")
    @classmethod
    def normalize_image_path(cls, value: object) -> Optional[str]:
        if value is None:
            return None
        return str(value).strip()

    @model_validator(mode="after")
    def _fill_default_image_path(self) -> "EquipmentPreset":
        if self.image_path is None:
            object.__setattr__(self, "image_path", default_equipment_image_relpath(self.code))
        return self

    def resolve_image_path(self, base_dir: Optional[Path] = None) -> Optional[Path]:
        """Resolve image_path to an existing local file, blocking UNC/device paths and relative escapes."""
        raw = (self.image_path or "").strip()
        if not raw or "\x00" in raw:
            return None
        if raw.startswith(("\\\\", "//", "\\/", "/\\")):
            return None
        try:
            p = Path(raw)
            if p.drive.startswith(("\\\\", "//")):
                return None
            if p.is_absolute():
                return p if p.is_file() else None
            if p.drive or p.root or ".." in p.parts:
                return None
            if base_dir is not None:
                candidate_roots = [base_dir.resolve()]
            else:
                app_root = mfg_quote.APP_ROOT.resolve()
                res_root = mfg_quote.RESOURCE_ROOT.resolve()
                candidate_roots = [app_root] if app_root == res_root else [app_root, res_root]
            for root_resolved in candidate_roots:
                candidate = (root_resolved / p).resolve()
                if not candidate.is_relative_to(root_resolved):
                    continue
                if candidate.is_file():
                    return candidate
            return None
        except (OSError, ValueError):
            return None


class MaterialPreset(BaseModel):
    """Named engineering material with density, unit price (RMB/kg), and blank allowance ratio."""

    model_config = ConfigDict(validate_assignment=True)

    code: str = Field(description="Unique non-empty material code (e.g. Q235-A, 45, 304).")
    name: str = Field(description="Display name of the material.")
    category: MaterialCategory = Field(description="Material category.")
    keywords: str = Field(default="", description="Comma-separated matching keywords.")
    density_g_cm3: float = Field(gt=0.0, default=7.85, description="Material density in g/cm³.")
    price_per_kg: float = Field(ge=0.0, description="Blank/stock unit price in RMB/kg.")
    blank_ratio: float = Field(ge=1.0, le=3.0, default=1.18, description="Default blank allowance ratio.")
    machinability_factor: float = Field(
        default=1.0, ge=0.3, le=3.0, description="切削/机加工时难度系数"
    )
    default_blank_form: str = Field(default="", description="默认毛坯形式")
    default_pre_process: str = Field(default="", description="默认备料/前道基础工艺")
    default_heat_treatment: str = Field(
        default="", description="默认推荐热处理代码/名称（图纸未显式指定时生效）"
    )
    default_surface_finish: str = Field(
        default="", description="默认推荐表面处理代码/名称（图纸未显式指定时生效）"
    )
    base_machining_notes: str = Field(
        default="", description="常见材料基础加工工艺说明（写入工艺卡）"
    )
    notes: str = Field(default="", description="Application scope and procurement notes.")

    @field_validator(
        "default_blank_form",
        "default_pre_process",
        "default_heat_treatment",
        "default_surface_finish",
        "base_machining_notes",
        mode="before",
    )
    @classmethod
    def normalize_machining_text_fields(cls, value: object) -> str:
        return str(value or "").strip()

    @field_validator("code", mode="before")
    @classmethod
    def validate_code(cls, value: object) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("材料编码不能为空")
        return text

    @field_validator("name", mode="before")
    @classmethod
    def validate_name(cls, value: object) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("材料名称不能为空")
        return text

    @field_validator("category", mode="before")
    @classmethod
    def validate_category(cls, value: object) -> str:
        text = str(value or "").strip()
        if text not in MATERIAL_CATEGORY_ORDER:
            raise ValueError(f"材料类别无效: {text!r}，必须属于 {list(MATERIAL_CATEGORY_ORDER)}")
        return text

    @field_validator("keywords", mode="before")
    @classmethod
    def normalize_keywords(cls, value: object) -> str:
        return _normalize_keywords(value)

    @field_validator("notes", mode="before")
    @classmethod
    def normalize_notes(cls, value: object) -> str:
        return str(value or "").strip()

    def keyword_list(self) -> List[str]:
        return _split_keywords(self.keywords)


class TreatmentPreset(BaseModel):
    """Named subcontract heat treatment or surface finish with unit price, batch minimum, and lead time."""

    model_config = ConfigDict(validate_assignment=True)

    code: str = Field(description="Unique non-empty treatment code (e.g. T235, HF52HRC, ZINC).")
    name: str = Field(description="Display name of the treatment process.")
    kind: TreatmentKind = Field(description="Treatment kind: heat_treat or surface_treat.")
    keywords: str = Field(default="", description="Comma-separated matching keywords.")
    price_per_kg: float = Field(ge=0.0, description="Unit processing price in RMB/kg.")
    batch_min_rmb: float = Field(ge=0.0, description="Minimum lot charge in RMB.")
    lead_days: float = Field(ge=0.0, description="Typical subcontract lead time in working days.")
    notes: str = Field(default="", description="Process scope and acceptance notes.")

    @field_validator("code", mode="before")
    @classmethod
    def validate_code(cls, value: object) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("工艺代码不能为空")
        return text

    @field_validator("name", mode="before")
    @classmethod
    def validate_name(cls, value: object) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("工艺名称不能为空")
        return text

    @field_validator("kind", mode="before")
    @classmethod
    def validate_kind(cls, value: object) -> str:
        text = str(value or "").strip()
        if text == "热处理":
            return "heat_treat"
        if text == "表面处理":
            return "surface_treat"
        if text not in ("heat_treat", "surface_treat"):
            raise ValueError(f"处理类别无效: {text!r}，必须为 heat_treat 或 surface_treat")
        return text

    @field_validator("keywords", mode="before")
    @classmethod
    def normalize_keywords(cls, value: object) -> str:
        return _normalize_keywords(value)

    @field_validator("notes", mode="before")
    @classmethod
    def normalize_notes(cls, value: object) -> str:
        return str(value or "").strip()

    def keyword_list(self) -> List[str]:
        return _split_keywords(self.keywords)


class OperationPreset(BaseModel):
    """Reusable shop-floor standard operation template bound to a workcenter and optional equipment code."""

    model_config = ConfigDict(validate_assignment=True)

    code: str = Field(description="Unique non-empty operation template code (e.g. OP-VMC-CNC).")
    name: str = Field(description="Standard operation display name.")
    step_type: StepType = Field(default="inhouse", description="inhouse, subcontract_ht, or subcontract_sf.")
    workcenter: str = Field(description="Default workcenter in ALL_STEP_WORKCENTERS.")
    equipment_code: Optional[str] = Field(default=None, description="Optional default EquipmentPreset.code.")
    default_setup_min: float = Field(ge=0.0, default=15.0, description="Default setup time in minutes.")
    default_run_min: float = Field(ge=0.0, default=15.0, description="Default per-unit run time in minutes.")
    default_description: str = Field(default="", description="Standard GB/T operation instruction text.")

    @field_validator("code", mode="before")
    @classmethod
    def validate_code(cls, value: object) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("标准工序模板编码不能为空")
        return text

    @field_validator("name", mode="before")
    @classmethod
    def validate_name(cls, value: object) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("标准工序名称不能为空")
        return text

    @field_validator("workcenter", mode="before")
    @classmethod
    def validate_workcenter(cls, value: object) -> str:
        text = str(value or "").strip()
        if text not in ALL_STEP_WORKCENTERS:
            raise ValueError(f"默认工种无效: {text!r}，必须属于 {list(ALL_STEP_WORKCENTERS)}")
        return text

    @field_validator("equipment_code", mode="before")
    @classmethod
    def normalize_equipment_code(cls, value: object) -> Optional[str]:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @field_validator("default_description", mode="before")
    @classmethod
    def normalize_description(cls, value: object) -> str:
        return str(value or "").strip()

    @model_validator(mode="after")
    def validate_step_type_consistency(self) -> "OperationPreset":
        if self.step_type == "inhouse":
            if self.workcenter not in WORKCENTER_ORDER:
                raise ValueError(f"自制工序模板的默认工种必须为车间工种，当前值无效: {self.workcenter!r}")
        elif self.step_type == "subcontract_ht":
            if self.workcenter != "外协热处理":
                raise ValueError(f"外协热处理工序模板的默认工种必须为「外协热处理」，当前为: {self.workcenter!r}")
            object.__setattr__(self, "equipment_code", None)
        elif self.step_type == "subcontract_sf":
            if self.workcenter != "外协表面处理":
                raise ValueError(f"外协表面处理工序模板的默认工种必须为「外协表面处理」，当前为: {self.workcenter!r}")
            object.__setattr__(self, "equipment_code", None)
        return self

    def to_process_step(self, step_no: int, rates: "ShopRatesConfig") -> "ProcessStep":
        """Instantiate a ProcessStep from this standard operation template using current shop rates."""
        if self.step_type == "inhouse":
            eq = rates.get_equipment(self.equipment_code) if self.equipment_code else None
            if eq is not None:
                wc_name = eq.workcenter
                eq_code: Optional[str] = eq.code
                eq_name = eq.name
            else:
                wc_name = self.workcenter if self.workcenter in rates.workcenters else "铣削/CNC"
                eq_code = None
                eq_name = rates.get_workcenter(wc_name).equipment_label
            return ProcessStep(
                step_no=step_no,
                name=self.name,
                workcenter=wc_name,
                equipment_code=eq_code,
                equipment=eq_name,
                description=self.default_description,
                step_type="inhouse",
                setup_hours=round(self.default_setup_min / 60.0, 4),
                run_hours_per_unit=round(self.default_run_min / 60.0, 4),
            )

        wc_label = "外协热处理" if self.step_type == "subcontract_ht" else "外协表面处理"
        eq_label = "外协热处理炉" if self.step_type == "subcontract_ht" else "外协发蓝槽 / 喷涂线"
        return ProcessStep(
            step_no=step_no,
            name=self.name,
            workcenter=wc_label,
            equipment_code=None,
            equipment=eq_label,
            description=self.default_description,
            step_type=self.step_type,
            setup_hours=0.0,
            run_hours_per_unit=0.0,
            total_hours=0.0,
            custom_rate_rmb_h=None,
            fixed_cost_rmb=None,
            cost_rmb=0.0,
        )


class WorkcenterConfig(BaseModel):
    """Shop floor workcenter rate and capacity parameters."""

    model_config = ConfigDict(validate_assignment=True)

    name: str
    hourly_rate: float = Field(ge=0.0, description="Hourly rate in RMB/h.")
    machine_count: int = Field(ge=1, default=1, description="Number of parallel machines/stations.")
    daily_hours: float = Field(gt=0.0, le=24.0, default=8.0, description="Shift working hours per day.")
    efficiency: float = Field(gt=0.0, le=1.0, default=0.85, description="Effective OEE/utilization factor.")
    equipment_label: str = Field(default="", description="Typical machine tool label for process cards.")

    @property
    def effective_daily_capacity_hours(self) -> float:
        return self.machine_count * self.daily_hours * self.efficiency


class ShopRatesConfig(BaseModel):
    """Configurable shop material rates, workcenter capacities, treatments, equipment, operations, and commercial quote settings."""

    model_config = ConfigDict(validate_assignment=True)

    preset_name: str = Field(default="车间实务工种费率")

    # Material unit prices in RMB/kg (kept synchronized with material_catalog for backward compatibility)
    material_prices: Dict[str, float] = Field(
        default_factory=lambda: {
            m.code: m.price_per_kg for m in ShopRatesConfig._default_workshop_material_catalog()
        }
    )

    # Blank allowance multiplier over net weight when geometry dims are unavailable
    blank_allowance_ratios: Dict[str, float] = Field(
        default_factory=lambda: {
            "铸铁件": 1.25,
            "钢件": 1.18,
            "型材件": 1.05,
            "焊接件": 1.00,
            "pulley": 1.25,
            "shaft_revolve": 1.28,
            "plate": 1.12,
            "housing": 1.30,
            "cast_housing": 1.25,
            "slide_guide": 1.22,
            "cam_rocker": 1.25,
            "gear": 1.30,
            "tube": 1.05,
        }
    )

    # Welding consumable mass fraction relative to weldment net weight
    welding_consumable_ratio: float = Field(default=0.035, ge=0.005, le=0.25)

    # 8 workshop workcenters
    workcenters: Dict[str, WorkcenterConfig] = Field(default_factory=dict)

    # Persistent Foundation Preset Libraries (v2.2)
    equipment_catalog: List[EquipmentPreset] = Field(
        default_factory=lambda: ShopRatesConfig._default_workshop_equipment_catalog()
    )
    material_catalog: List[MaterialPreset] = Field(
        default_factory=lambda: ShopRatesConfig._default_workshop_material_catalog()
    )
    treatment_catalog: List[TreatmentPreset] = Field(
        default_factory=lambda: ShopRatesConfig._default_workshop_treatment_catalog()
    )
    operation_presets: List[OperationPreset] = Field(
        default_factory=lambda: ShopRatesConfig._default_operation_presets()
    )

    # Subcontract heat treatment rates (RMB/kg) and lot minimum (synchronized with treatment_catalog)
    heat_treat_rates: Dict[str, float] = Field(
        default_factory=lambda: {
            t.code: t.price_per_kg
            for t in ShopRatesConfig._default_workshop_treatment_catalog()
            if t.kind == "heat_treat"
        }
    )
    heat_treat_batch_min_rmb: float = Field(default=80.0, ge=0.0)

    # Surface treatment rates (RMB/kg) and lot minimum (synchronized with treatment_catalog)
    surface_treat_rates: Dict[str, float] = Field(
        default_factory=lambda: {
            t.code: t.price_per_kg
            for t in ShopRatesConfig._default_workshop_treatment_catalog()
            if t.kind == "surface_treat"
        }
    )
    surface_treat_batch_min_rmb: float = Field(default=60.0, ge=0.0)

    # External procurement and subcontract lead times (working days)
    material_procurement_lead_days: float = Field(default=4.0, ge=0.0)
    external_heat_treat_lead_days: float = Field(default=4.0, ge=0.0)
    external_surface_treat_lead_days: float = Field(default=2.0, ge=0.0)

    # Machine-level final assembly, trial run, and painting hours per set
    final_assembly_hours_per_set: float = Field(default=28.0, ge=0.0)

    # Commercial quotation parameters
    batch_sets: int = Field(default=1, ge=1)
    overhead_pct: float = Field(default=10.0, ge=0.0, le=100.0)
    profit_pct: float = Field(default=12.0, ge=0.0, le=100.0)
    vat_pct: float = Field(default=13.0, ge=0.0, le=50.0)
    include_vat: bool = Field(default=True)

    # Internal sync snapshots (not serialized)
    _initialized: bool = PrivateAttr(default=False)
    _last_material_prices: Dict[str, float] = PrivateAttr(default_factory=dict)
    _last_ht_rates: Dict[str, float] = PrivateAttr(default_factory=dict)
    _last_sf_rates: Dict[str, float] = PrivateAttr(default_factory=dict)
    _mat_catalog_sig: Optional[tuple] = PrivateAttr(default=None)
    _mat_resolve_cache: Dict[tuple[str, str, str], MaterialPreset] = PrivateAttr(default_factory=dict)

    def model_copy(
        self,
        *,
        update: Mapping[str, Any] | None = None,
        deep: bool = False,
    ) -> ShopRatesConfig:
        copied = super().model_copy(update=update, deep=deep)
        copied._mat_catalog_sig = None
        copied._mat_resolve_cache = {}
        return copied

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_dicts_to_catalogs(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        payload = dict(data)

        # Legacy JSON / kwargs providing material_prices without material_catalog
        if not payload.get("material_catalog") and isinstance(payload.get("material_prices"), dict) and payload["material_prices"]:
            mats = cls._default_workshop_material_catalog()
            by_code = {m.code: m for m in mats}
            for k, v in payload["material_prices"].items():
                key = str(k).strip()
                if not key:
                    continue
                price = float(v)
                if key in by_code:
                    by_code[key].price_per_kg = price
                else:
                    mats.append(
                        MaterialPreset(
                            code=key,
                            name=key,
                            category="钢件",
                            keywords=key,
                            density_g_cm3=7.85,
                            price_per_kg=price,
                            blank_ratio=1.18,
                            notes="兼容旧版材料单价配置",
                        )
                    )
            payload["material_catalog"] = mats

        # Legacy JSON / kwargs providing heat_treat_rates/surface_treat_rates/batch_mins without treatment_catalog
        legacy_treat_keys = (
            "heat_treat_rates",
            "surface_treat_rates",
            "heat_treat_batch_min_rmb",
            "surface_treat_batch_min_rmb",
        )
        if not payload.get("treatment_catalog") and any(k in payload for k in legacy_treat_keys):
            treats = cls._default_workshop_treatment_catalog()
            ht_by_code = {t.code: t for t in treats if t.kind == "heat_treat"}
            sf_by_code = {t.code: t for t in treats if t.kind == "surface_treat"}

            ht_min_raw = payload.get("heat_treat_batch_min_rmb")
            sf_min_raw = payload.get("surface_treat_batch_min_rmb")
            ht_lead = float(payload.get("external_heat_treat_lead_days", 4.0))
            sf_lead = float(payload.get("external_surface_treat_lead_days", 2.0))

            legacy_ht_codes = {"T235", "T265", "42HRC", "48HRC", "去应力退火"}
            if ht_min_raw is not None:
                ht_min_val = float(ht_min_raw)
                for t in treats:
                    if t.kind == "heat_treat" and (t.code in legacy_ht_codes or abs(ht_min_val - 80.0) > 1e-6):
                        t.batch_min_rmb = ht_min_val

            legacy_sf_codes = {"发蓝", "喷漆/防锈"}
            if sf_min_raw is not None:
                sf_min_val = float(sf_min_raw)
                for t in treats:
                    if t.kind == "surface_treat" and (t.code in legacy_sf_codes or abs(sf_min_val - 60.0) > 1e-6):
                        t.batch_min_rmb = sf_min_val

            if isinstance(payload.get("heat_treat_rates"), dict):
                for k, v in payload["heat_treat_rates"].items():
                    key = str(k).strip()
                    if not key:
                        continue
                    rate = float(v)
                    if key in ht_by_code:
                        ht_by_code[key].price_per_kg = rate
                    else:
                        treats.append(
                            TreatmentPreset(
                                code=key,
                                name=key,
                                kind="heat_treat",
                                keywords=key,
                                price_per_kg=rate,
                                batch_min_rmb=float(ht_min_raw) if ht_min_raw is not None else 80.0,
                                lead_days=ht_lead,
                                notes="兼容旧版热处理配置",
                            )
                        )

            if isinstance(payload.get("surface_treat_rates"), dict):
                for k, v in payload["surface_treat_rates"].items():
                    key = str(k).strip()
                    if not key:
                        continue
                    rate = float(v)
                    if key in sf_by_code:
                        sf_by_code[key].price_per_kg = rate
                    else:
                        treats.append(
                            TreatmentPreset(
                                code=key,
                                name=key,
                                kind="surface_treat",
                                keywords=key,
                                price_per_kg=rate,
                                batch_min_rmb=float(sf_min_raw) if sf_min_raw is not None else 60.0,
                                lead_days=sf_lead,
                                notes="兼容旧版表面处理配置",
                            )
                        )
            payload["treatment_catalog"] = treats

        return payload

    @field_validator("workcenters", mode="after")
    @classmethod
    def ensure_all_workcenters(
        cls, value: Dict[str, WorkcenterConfig]
    ) -> Dict[str, WorkcenterConfig]:
        if not value:
            return cls._default_workshop_workcenters()
        merged = cls._default_workshop_workcenters()
        merged.update(value)
        return merged

    @field_validator("equipment_catalog", mode="after")
    @classmethod
    def validate_equipment_catalog(
        cls, value: List[EquipmentPreset]
    ) -> List[EquipmentPreset]:
        if not value:
            return cls._default_workshop_equipment_catalog()
        seen: set[str] = set()
        for eq in value:
            if eq.code in seen:
                raise ValueError(f"设备编码重复: {eq.code}")
            seen.add(eq.code)
        return value

    @field_validator("material_catalog", mode="after")
    @classmethod
    def validate_material_catalog(
        cls, value: List[MaterialPreset]
    ) -> List[MaterialPreset]:
        if not value:
            return cls._default_workshop_material_catalog()
        seen: set[str] = set()
        for mat in value:
            if mat.code in seen:
                raise ValueError(f"材料编码重复: {mat.code}")
            seen.add(mat.code)
        return value

    @field_validator("treatment_catalog", mode="after")
    @classmethod
    def validate_treatment_catalog(
        cls, value: List[TreatmentPreset]
    ) -> List[TreatmentPreset]:
        if not value:
            return cls._default_workshop_treatment_catalog()
        seen: set[str] = set()
        for tr in value:
            if tr.code in seen:
                raise ValueError(f"热处理/表面处理工艺代码重复: {tr.code}")
            seen.add(tr.code)
        return value

    @field_validator("operation_presets", mode="after")
    @classmethod
    def validate_operation_presets(
        cls, value: List[OperationPreset]
    ) -> List[OperationPreset]:
        if not value:
            return cls._default_operation_presets()
        seen: set[str] = set()
        for op in value:
            if op.code in seen:
                raise ValueError(f"标准工序模板编码重复: {op.code}")
            seen.add(op.code)
        return value

    @model_validator(mode="after")
    def _sync_dicts_on_init(self) -> "ShopRatesConfig":
        if not self._initialized:
            self._rebuild_material_prices_from_catalog()
            self._rebuild_treatment_rates_from_catalog()
            self._initialized = True
        return self

    def _rebuild_material_prices_from_catalog(self) -> None:
        synced = {m.code: m.price_per_kg for m in self.material_catalog}
        object.__setattr__(self, "material_prices", dict(synced))
        self._last_material_prices = dict(synced)

    def _rebuild_treatment_rates_from_catalog(self) -> None:
        ht_synced = {t.code: t.price_per_kg for t in self.treatment_catalog if t.kind == "heat_treat"}
        sf_synced = {t.code: t.price_per_kg for t in self.treatment_catalog if t.kind == "surface_treat"}
        object.__setattr__(self, "heat_treat_rates", dict(ht_synced))
        object.__setattr__(self, "surface_treat_rates", dict(sf_synced))
        self._last_ht_rates = dict(ht_synced)
        self._last_sf_rates = dict(sf_synced)

    def sync_catalogs(self) -> None:
        """Reconcile in-place edits made to either catalog objects or legacy rate dicts."""
        # 1. Material catalog <-> material_prices
        mat_by_code = {m.code: m for m in self.material_catalog}
        for code, mat in mat_by_code.items():
            cat_val = mat.price_per_kg
            dict_val = self.material_prices.get(code)
            prev_val = self._last_material_prices.get(code)
            if dict_val is not None and prev_val is not None:
                if abs(cat_val - prev_val) > 1e-9:
                    self.material_prices[code] = cat_val
                elif abs(dict_val - prev_val) > 1e-9:
                    mat.price_per_kg = float(dict_val)
            else:
                self.material_prices[code] = cat_val
        for code, dict_val in list(self.material_prices.items()):
            if code not in mat_by_code:
                self.material_catalog.append(
                    MaterialPreset(
                        code=code,
                        name=code,
                        category="钢件",
                        keywords=code,
                        density_g_cm3=7.85,
                        price_per_kg=float(dict_val),
                        blank_ratio=1.18,
                        notes="运行时补充材料",
                    )
                )
        self._rebuild_material_prices_from_catalog()

        # 2. Treatment catalog <-> heat_treat_rates & surface_treat_rates
        ht_by_code = {t.code: t for t in self.treatment_catalog if t.kind == "heat_treat"}
        for code, tr in ht_by_code.items():
            cat_val = tr.price_per_kg
            dict_val = self.heat_treat_rates.get(code)
            prev_val = self._last_ht_rates.get(code)
            if dict_val is not None and prev_val is not None:
                if abs(cat_val - prev_val) > 1e-9:
                    self.heat_treat_rates[code] = cat_val
                elif abs(dict_val - prev_val) > 1e-9:
                    tr.price_per_kg = float(dict_val)
            else:
                self.heat_treat_rates[code] = cat_val
        for code, dict_val in list(self.heat_treat_rates.items()):
            if code not in ht_by_code and code not in {t.code for t in self.treatment_catalog}:
                self.treatment_catalog.append(
                    TreatmentPreset(
                        code=code,
                        name=code,
                        kind="heat_treat",
                        keywords=code,
                        price_per_kg=float(dict_val),
                        batch_min_rmb=self.heat_treat_batch_min_rmb,
                        lead_days=self.external_heat_treat_lead_days,
                        notes="运行时补充热处理",
                    )
                )

        sf_by_code = {t.code: t for t in self.treatment_catalog if t.kind == "surface_treat"}
        for code, tr in sf_by_code.items():
            cat_val = tr.price_per_kg
            dict_val = self.surface_treat_rates.get(code)
            prev_val = self._last_sf_rates.get(code)
            if dict_val is not None and prev_val is not None:
                if abs(cat_val - prev_val) > 1e-9:
                    self.surface_treat_rates[code] = cat_val
                elif abs(dict_val - prev_val) > 1e-9:
                    tr.price_per_kg = float(dict_val)
            else:
                self.surface_treat_rates[code] = cat_val
        for code, dict_val in list(self.surface_treat_rates.items()):
            if code not in sf_by_code and code not in {t.code for t in self.treatment_catalog}:
                self.treatment_catalog.append(
                    TreatmentPreset(
                        code=code,
                        name=code,
                        kind="surface_treat",
                        keywords=code,
                        price_per_kg=float(dict_val),
                        batch_min_rmb=self.surface_treat_batch_min_rmb,
                        lead_days=self.external_surface_treat_lead_days,
                        notes="运行时补充表面处理",
                    )
                )
        self._rebuild_treatment_rates_from_catalog()

    def __setattr__(self, name: str, value: object) -> None:
        super().__setattr__(name, value)
        if not getattr(self, "_initialized", False):
            return
        if name == "material_catalog":
            self._rebuild_material_prices_from_catalog()
        elif name == "material_prices":
            self.sync_catalogs()
        elif name == "treatment_catalog":
            self._rebuild_treatment_rates_from_catalog()
        elif name in ("heat_treat_rates", "surface_treat_rates"):
            self.sync_catalogs()
        elif name == "heat_treat_batch_min_rmb":
            for tr in self.treatment_catalog:
                if tr.kind == "heat_treat":
                    tr.batch_min_rmb = float(self.heat_treat_batch_min_rmb)
        elif name == "surface_treat_batch_min_rmb":
            for tr in self.treatment_catalog:
                if tr.kind == "surface_treat":
                    tr.batch_min_rmb = float(self.surface_treat_batch_min_rmb)

    @staticmethod
    def _default_workshop_workcenters() -> Dict[str, WorkcenterConfig]:
        return {
            "下料切割": WorkcenterConfig(
                name="下料切割",
                hourly_rate=55.0,
                machine_count=2,
                daily_hours=8.0,
                efficiency=0.85,
                equipment_label="数控激光切割机 / 带锯床",
            ),
            "车削": WorkcenterConfig(
                name="车削",
                hourly_rate=50.0,
                machine_count=3,
                daily_hours=8.0,
                efficiency=0.85,
                equipment_label="数控车床 CK6150 / 普通车床 CA6140",
            ),
            "铣削/CNC": WorkcenterConfig(
                name="铣削/CNC",
                hourly_rate=65.0,
                machine_count=3,
                daily_hours=8.0,
                efficiency=0.85,
                equipment_label="立式加工中心 VMC850 / 万能铣床",
            ),
            "大型龙门镗铣": WorkcenterConfig(
                name="大型龙门镗铣",
                hourly_rate=120.0,
                machine_count=1,
                daily_hours=8.0,
                efficiency=0.85,
                equipment_label="数控龙门铣镗床 (2500×1800)",
            ),
            "钻攻插槽": WorkcenterConfig(
                name="钻攻插槽",
                hourly_rate=45.0,
                machine_count=2,
                daily_hours=8.0,
                efficiency=0.85,
                equipment_label="摇臂钻床 Z3050 / 插床 B5032",
            ),
            "精密磨削": WorkcenterConfig(
                name="精密磨削",
                hourly_rate=70.0,
                machine_count=1,
                daily_hours=8.0,
                efficiency=0.85,
                equipment_label="精密平面磨床 / 外圆磨床",
            ),
            "铆焊": WorkcenterConfig(
                name="铆焊",
                hourly_rate=55.0,
                machine_count=2,
                daily_hours=8.0,
                efficiency=0.85,
                equipment_label="CO2气体保护焊机 / 铆焊平台",
            ),
            "装配调试": WorkcenterConfig(
                name="装配调试",
                hourly_rate=50.0,
                machine_count=2,
                daily_hours=8.0,
                efficiency=0.85,
                equipment_label="钳工装配台 / 整机试车区",
            ),
        }

    @staticmethod
    def _default_workshop_equipment_catalog() -> List[EquipmentPreset]:
        return [
            EquipmentPreset(
                code="EQ-SAW",
                name="金属带锯床 GZ4230",
                workcenter="下料切割",
                hourly_rate=35.0,
                notes="棒料、型材、扁钢及厚坯定尺锯切下料",
            ),
            EquipmentPreset(
                code="EQ-LASER",
                name="光纤激光切割机 3000W",
                workcenter="下料切割",
                hourly_rate=85.0,
                notes="碳钢板外轮廓与通孔套料激光切割（t1~t16）",
            ),
            EquipmentPreset(
                code="EQ-BEND",
                name="数控折弯机 WC67Y",
                workcenter="下料切割",
                hourly_rate=65.0,
                notes="钣金及中厚板折弯成形与角度校核",
            ),
            EquipmentPreset(
                code="EQ-LATHE-MAN",
                name="普通车床 CA6140",
                workcenter="车削",
                hourly_rate=45.0,
                notes="垫片、短套、焊前坡口倒角及简单粗车修整",
            ),
            EquipmentPreset(
                code="EQ-LATHE-CNC",
                name="数控车床 CK6150",
                workcenter="车削",
                hourly_rate=60.0,
                notes="V带轮、多台阶轴、曲盘、精密螺纹与基准孔车削",
            ),
            EquipmentPreset(
                code="EQ-MILL-MAN",
                name="万能升降台铣床 X6132",
                workcenter="铣削/CNC",
                hourly_rate=50.0,
                notes="管件端面铣平、粗铣六面、键槽扁方及焊件轻修整",
            ),
            EquipmentPreset(
                code="EQ-VMC850",
                name="立式加工中心 VMC850",
                workcenter="铣削/CNC",
                hourly_rate=75.0,
                notes="多件联铣、斜面/轮廓/分度铣齿、轴承座精密镗铣",
            ),
            EquipmentPreset(
                code="EQ-GANTRY",
                name="数控龙门铣镗床 2500×1800",
                workcenter="大型龙门镗铣",
                hourly_rate=130.0,
                notes="大型焊接主框架去应力后精铣基准面与导轨安装面",
            ),
            EquipmentPreset(
                code="EQ-DRILL",
                name="摇臂钻床 Z3050",
                workcenter="钻攻插槽",
                hourly_rate=40.0,
                notes="孔系钻削、锪平底沉孔、攻丝与合装配铰销孔",
            ),
            EquipmentPreset(
                code="EQ-SLOTTER",
                name="立式插床 B5032",
                workcenter="钻攻插槽",
                hourly_rate=45.0,
                notes="皮带轮、曲盘及齿轮内孔键槽插削",
            ),
            EquipmentPreset(
                code="EQ-GRIND-SURF",
                name="精密平面磨床 M7130",
                workcenter="精密磨削",
                hourly_rate=65.0,
                notes="导轨板、滑板头及平板类淬火后电磁吸盘联磨",
            ),
            EquipmentPreset(
                code="EQ-GRIND-CYL",
                name="万能外圆磨床 M1432",
                workcenter="精密磨削",
                hourly_rate=75.0,
                notes="主轴配合轴颈、精密衬套与齿轮基准面热后精磨",
            ),
            EquipmentPreset(
                code="EQ-WELD-CO2",
                name="CO2气保焊机/铆焊平台",
                workcenter="铆焊",
                hourly_rate=55.0,
                notes="焊接结构件工装组对点焊、CO2满焊、校形与清渣",
            ),
            EquipmentPreset(
                code="EQ-ASM",
                name="钳工装配与试车工位",
                workcenter="装配调试",
                hourly_rate=50.0,
                notes="整机机械总装、传动调试、电气接线与空载试车",
            ),
            EquipmentPreset(
                code="EQ-FLAME",
                name="数控火焰/等离子切割机",
                workcenter="下料切割",
                hourly_rate=60.0,
                notes="中厚碳钢板（t16~t80）外轮廓切割与焊前坡口下料",
            ),
            EquipmentPreset(
                code="EQ-SHEAR",
                name="液压剪板机 QC12Y",
                workcenter="下料切割",
                hourly_rate=45.0,
                notes="薄板与中板直线条料批量剪裁下料（t1~t12）",
            ),
            EquipmentPreset(
                code="EQ-BORING",
                name="卧式数显镗床 T611",
                workcenter="铣削/CNC",
                hourly_rate=95.0,
                notes="箱体、轴承座与焊接支架大型精密同轴孔系精镗",
            ),
            EquipmentPreset(
                code="EQ-WEDM",
                name="中走丝线切割 DK7740",
                workcenter="钻攻插槽",
                hourly_rate=50.0,
                notes="淬火件异形孔、窄键槽、精密通槽及齿形线切割",
            ),
            EquipmentPreset(
                code="EQ-TAP",
                name="气动/电动攻丝机 M3-M24",
                workcenter="钻攻插槽",
                hourly_rate=35.0,
                notes="多孔位工件 M3~M24 批量垂直攻丝与回丝清理",
            ),
            EquipmentPreset(
                code="EQ-TIG",
                name="氩弧焊机 TIG-315",
                workcenter="铆焊",
                hourly_rate=65.0,
                notes="不锈钢、薄壁件及精密焊缝氩弧打底与美观成形焊",
            ),
        ]

    @staticmethod
    def _default_workshop_material_catalog() -> List[MaterialPreset]:
        return [
            MaterialPreset(
                code="Q235-A",
                name="Q235-A 碳素结构钢",
                category="钢件",
                keywords="Q235,Q235A,Q235B,A3",
                density_g_cm3=7.85,
                price_per_kg=5.0,
                blank_ratio=1.15,
                machinability_factor=1.00,
                default_blank_form="钢板/扁钢下料",
                default_pre_process="激光切割/带锯定尺下料",
                base_machining_notes="常规碳钢切削参数；薄板注意校平与割渣清理，焊接件焊后需清理飞溅。",
                notes="常用碳素钢板、扁钢、支架及一般结构焊接件",
            ),
            MaterialPreset(
                code="Q355B",
                name="Q355B 低合金高强钢",
                category="钢件",
                keywords="Q355,Q355B,Q345,Q345B,16Mn",
                density_g_cm3=7.85,
                price_per_kg=5.6,
                blank_ratio=1.15,
                machinability_factor=1.08,
                default_blank_form="中厚钢板下料",
                default_pre_process="数控激光/火焰定尺下料",
                base_machining_notes="低合金高强钢切削抗力略高，厚板焊接前宜预热并注意焊后去应力。",
                notes="重载机架、承力侧板与高强度焊接结构件",
            ),
            MaterialPreset(
                code="45",
                name="45# 优质碳素结构钢",
                category="钢件",
                keywords="45#,45钢,S45C,1045",
                density_g_cm3=7.85,
                price_per_kg=5.8,
                blank_ratio=1.20,
                machinability_factor=1.05,
                default_blank_form="圆钢/厚板毛坯",
                default_pre_process="带锯定尺下料与粗加工留量",
                base_machining_notes="调质件遵循粗加工→热处理→精加工/磨削顺序，单边精磨留量 0.25~0.35mm。",
                notes="传动轴、套筒、导轨板、紧固螺栓与调质机加件",
            ),
            MaterialPreset(
                code="40Cr",
                name="40Cr 合金结构钢",
                category="钢件",
                keywords="40Cr,40CR",
                density_g_cm3=7.85,
                price_per_kg=7.5,
                blank_ratio=1.22,
                machinability_factor=1.15,
                default_blank_form="圆钢/锻坯毛坯",
                default_pre_process="带锯定尺下料（必要时正火软化）",
                base_machining_notes="合金调质钢切削韧性较高，宜选用涂层硬质合金刀片并充分乳化液冷却，热后精磨。",
                notes="重载主轴、齿轮、滑板头与耐磨淬火件",
            ),
            MaterialPreset(
                code="42CrMo",
                name="42CrMo 合金调质钢",
                category="钢件",
                keywords="42CrMo,42CRMO,SCM440",
                density_g_cm3=7.85,
                price_per_kg=10.5,
                blank_ratio=1.25,
                machinability_factor=1.22,
                default_blank_form="锻坯/圆钢棒料",
                default_pre_process="带锯下料与粗车/粗铣留精量",
                base_machining_notes="高强合金钢进给宜稳、切深适中，重切削防让刀；调质后精加工需控热变形。",
                notes="高载荷传动轴、大模数齿轮与高强度精密紧固件",
            ),
            MaterialPreset(
                code="20CrMo",
                name="20CrMo 渗碳合金钢",
                category="钢件",
                keywords="20CrMo,20CRMO,20CrMnTi,SCM420",
                density_g_cm3=7.85,
                price_per_kg=10.8,
                blank_ratio=1.28,
                machinability_factor=1.20,
                default_blank_form="模锻件/圆钢锻坯",
                default_pre_process="正火检验与粗车定位基准",
                base_machining_notes="渗碳钢齿坯/凸轮渗碳前留单边磨量 0.15~0.25mm，非渗碳区预留防渗余量或涂防渗层。",
                notes="弧齿锥齿轮、蜗线斜齿轮、重载渗碳齿轮与凸轮件",
            ),
            MaterialPreset(
                code="Cr12MoV",
                name="Cr12MoV 冷作模具钢",
                category="钢件",
                keywords="Cr12MoV,CR12MOV,SKD11,D2,Cr12,模具钢",
                density_g_cm3=7.85,
                price_per_kg=24.0,
                blank_ratio=1.28,
                machinability_factor=1.45,
                default_blank_form="退火模块/锻件毛坯",
                default_pre_process="球化退火料带锯下料与六面粗铣",
                base_machining_notes="冷镦机切刀/模具镶块常用料；淬火前完成钻攻/粗轮廓，热后采用线切割或精密磨削成形。",
                notes="冷镦机切刀、模具镶块、高耐磨凸轮与重载导板",
            ),
            MaterialPreset(
                code="GCr15",
                name="GCr15 高碳铬轴承钢",
                category="钢件",
                keywords="GCr15,GCR15,SUJ2",
                density_g_cm3=7.85,
                price_per_kg=11.5,
                blank_ratio=1.25,
                machinability_factor=1.30,
                default_blank_form="球化退火圆钢/管坯",
                default_pre_process="带锯定尺下料",
                base_machining_notes="高碳铬轴承钢淬火硬度高（60~62HRC），热后精加工仅安排精密磨削并防磨削烧伤。",
                notes="高耐磨导柱、滚轮、精密衬套与耐磨轴套",
            ),
            MaterialPreset(
                code="HT250",
                name="HT250 灰铸铁毛坯",
                category="铸铁件",
                keywords="HT150,HT200,HT250,HT300,FC150,FC200,FC250,FC300,GA350,GG25,灰铸铁,铸铁",
                density_g_cm3=7.25,
                price_per_kg=8.5,
                blank_ratio=1.25,
                machinability_factor=0.92,
                default_blank_form="砂型铸造毛坯",
                default_pre_process="铸坯喷丸清砂、去飞边与时效去应力",
                base_machining_notes="灰铸铁断屑性能好，粗精加工分开并控制夹紧变形，非加工面喷涂防锈底漆。",
                notes="V型皮带轮、刹车座、箱体、端盖等灰铸铁砂型铸造毛坯",
            ),
            MaterialPreset(
                code="QT450",
                name="QT450 球墨铸铁毛坯",
                category="铸铁件",
                keywords="QT400,QT450,QT500,QT600,FCD400,FCD450,FCD500,FCD600,FCD700,GGG50,球墨铸铁,球铁",
                density_g_cm3=7.30,
                price_per_kg=10.0,
                blank_ratio=1.25,
                machinability_factor=1.10,
                default_blank_form="砂型铸造毛坯",
                default_pre_process="铸坯清砂检验、去飞边与人工时效",
                base_machining_notes="球墨铸铁/FCD600 强度与韧性较高，切速较灰铁降低 15%~20%，大型滑板/箱体须分粗精铣与时效稳定。",
                notes="高韧性主滑板、大齿轮、轴承座、曲柄与重载球铁铸造件",
            ),
            MaterialPreset(
                code="304",
                name="304 奥氏体不锈钢",
                category="钢件",
                keywords="304,SUS304,06Cr19Ni10,不锈钢",
                density_g_cm3=7.93,
                price_per_kg=18.5,
                blank_ratio=1.18,
                machinability_factor=1.35,
                default_blank_form="不锈钢板/圆棒下料",
                default_pre_process="激光切割/带锯下料与去毛刺",
                base_machining_notes="奥氏体不锈钢加工硬化严重、导热差，宜低切速、锋利正前角刀具、足量极压切削液防粘刀。",
                notes="耐腐蚀护罩、洁净机构板件与不锈钢轴套",
            ),
            MaterialPreset(
                code="6061",
                name="6061-T6 工业铝合金",
                category="有色金属",
                keywords="6061,6061-T6,AL6061,铝合金,铝板",
                density_g_cm3=2.70,
                price_per_kg=24.0,
                blank_ratio=1.20,
                machinability_factor=0.72,
                default_blank_form="铝板/铝棒定尺下料",
                default_pre_process="精密锯切下料",
                base_machining_notes="铝合金高转速轻切深加工，采用铝用大前角立铣刀并防压伤与装夹回弹。",
                notes="轻量化夹具板、气动安装块与精密CNC铝件",
            ),
            MaterialPreset(
                code="H59",
                name="H59 黄铜棒/板",
                category="有色金属",
                keywords="H59,H62,HPb59,黄铜,铜套",
                density_g_cm3=8.40,
                price_per_kg=52.0,
                blank_ratio=1.25,
                machinability_factor=0.78,
                default_blank_form="黄铜棒/铜套管坯",
                default_pre_process="带锯定尺下料",
                base_machining_notes="黄铜易切削、延展性好，精车/精镗采用锋利小圆弧刀尖控制毛刺与内孔圆度。",
                notes="滑动轴承衬套、耐磨滑块、蜗轮与导电件",
            ),
            MaterialPreset(
                code="tube",
                name="方矩钢管/槽钢型材",
                category="型材件",
                keywords="方钢管,矩形钢管,槽钢,角钢,焊管,钢管,型材",
                density_g_cm3=7.85,
                price_per_kg=5.5,
                blank_ratio=1.05,
                machinability_factor=1.00,
                default_blank_form="型材定尺毛坯",
                default_pre_process="型材带锯定尺锯切与去毛刺",
                base_machining_notes="方矩管/槽钢下料控制端面垂直度与总长公差，薄壁钻孔防塌边。",
                notes="机架焊接方管、矩形管、槽钢及定尺型材",
            ),
            MaterialPreset(
                code="welding_consumable",
                name="焊接辅料(焊丝/保护气)",
                category="焊接辅料",
                keywords="焊丝,焊条,保护气,焊接辅料",
                density_g_cm3=7.85,
                price_per_kg=14.0,
                blank_ratio=1.00,
                machinability_factor=1.00,
                default_blank_form="焊接辅料消耗",
                default_pre_process="焊丝/保护气领料核验",
                base_machining_notes="仅用于焊接组合件辅料折算，不参与切削工时系数缩放。",
                notes="焊接组合件焊丝、焊条与CO2/氩气保护耗材",
            ),
        ]

    @staticmethod
    def _default_workshop_treatment_catalog() -> List[TreatmentPreset]:
        return [
            TreatmentPreset(
                code="T235",
                name="调质处理 T235 (HB220~250)",
                kind="heat_treat",
                keywords="T235",
                price_per_kg=3.5,
                batch_min_rmb=80.0,
                lead_days=4.0,
                notes="45/40Cr 轴套、轴承座及常规传动件整体调质",
            ),
            TreatmentPreset(
                code="T265",
                name="高温调质 T265 (HB250~280)",
                kind="heat_treat",
                keywords="T265",
                price_per_kg=3.8,
                batch_min_rmb=80.0,
                lead_days=4.0,
                notes="45/40Cr 滑板头及高强度受力件调质处理",
            ),
            TreatmentPreset(
                code="42HRC",
                name="淬火回火 42~45HRC",
                kind="heat_treat",
                keywords="42HRC,42~45HRC",
                price_per_kg=6.5,
                batch_min_rmb=80.0,
                lead_days=4.0,
                notes="齿轮、星轮与导轨板中等硬度耐磨淬火",
            ),
            TreatmentPreset(
                code="48HRC",
                name="淬火回火 ≥48HRC",
                kind="heat_treat",
                keywords="48HRC,48~52HRC",
                price_per_kg=7.5,
                batch_min_rmb=80.0,
                lead_days=4.0,
                notes="40Cr 滑板头及高耐磨导向面整体淬火回火",
            ),
            TreatmentPreset(
                code="HF52HRC",
                name="高频表面淬火 50~55HRC",
                kind="heat_treat",
                keywords="高频,表面淬火,高频淬火",
                price_per_kg=5.5,
                batch_min_rmb=100.0,
                lead_days=3.0,
                notes="轴颈、齿面与导轨工作面感应高频局部淬火",
            ),
            TreatmentPreset(
                code="CARB60",
                name="渗碳淬火 58~62HRC",
                kind="heat_treat",
                keywords="渗碳,渗碳淬火,60HRC",
                price_per_kg=9.5,
                batch_min_rmb=150.0,
                lead_days=5.0,
                notes="20CrMnTi/20Cr 重载齿轮、凸轮与高耐磨销轴渗碳淬火",
            ),
            TreatmentPreset(
                code="去应力退火",
                name="焊后去应力退火/时效",
                kind="heat_treat",
                keywords="去应力退火,去应力,退火,时效",
                price_per_kg=2.2,
                batch_min_rmb=80.0,
                lead_days=2.0,
                notes="大型焊接框架与动静滑板焊后消除残余应力",
            ),
            TreatmentPreset(
                code="发蓝",
                name="碱性发蓝/发黑防锈",
                kind="surface_treat",
                keywords="发蓝,发黑",
                price_per_kg=3.0,
                batch_min_rmb=60.0,
                lead_days=2.0,
                notes="轴类、导轨、紧固件及精加工钢件发蓝防锈",
            ),
            TreatmentPreset(
                code="喷漆/防锈",
                name="工业防锈底漆与面漆涂装",
                kind="surface_treat",
                keywords="喷漆/防锈,喷漆,涂装,防锈漆",
                price_per_kg=2.0,
                batch_min_rmb=60.0,
                lead_days=2.0,
                notes="焊接机架、护罩及大型结构件除锈打磨喷漆",
            ),
            TreatmentPreset(
                code="ZINC",
                name="电镀白锌/彩锌",
                kind="surface_treat",
                keywords="镀锌,白锌,彩锌,蓝白锌",
                price_per_kg=3.8,
                batch_min_rmb=80.0,
                lead_days=2.0,
                notes="碳钢板件、支架与连接件防腐蚀电镀锌处理",
            ),
            TreatmentPreset(
                code="CHROME",
                name="镀硬铬",
                kind="surface_treat",
                keywords="镀铬,硬铬,镀硬铬",
                price_per_kg=12.0,
                batch_min_rmb=150.0,
                lead_days=3.0,
                notes="液压活塞杆、精密导柱与高耐磨轴径镀硬铬",
            ),
            TreatmentPreset(
                code="POWDER",
                name="静电喷塑",
                kind="surface_treat",
                keywords="喷塑,烤漆,粉末喷涂",
                price_per_kg=3.2,
                batch_min_rmb=100.0,
                lead_days=2.0,
                notes="钣金外罩、电控箱壳体与防护门静电粉末喷塑",
            ),
        ]

    @staticmethod
    def _default_operation_presets() -> List[OperationPreset]:
        return [
            OperationPreset(
                code="OP-SAW-CUT",
                name="带锯定尺下料",
                step_type="inhouse",
                workcenter="下料切割",
                equipment_code="EQ-SAW",
                default_setup_min=10.0,
                default_run_min=5.0,
                default_description="按毛坯定尺长度在带锯床上锯切棒料/型材/扁钢，清理端面毛刺。",
            ),
            OperationPreset(
                code="OP-LASER-CUT",
                name="激光切割下料",
                step_type="inhouse",
                workcenter="下料切割",
                equipment_code="EQ-LASER",
                default_setup_min=15.0,
                default_run_min=12.0,
                default_description="光纤激光套料切割碳钢板外轮廓及通孔，去割渣校平倒钝。",
            ),
            OperationPreset(
                code="OP-FLAME-CUT",
                name="数控火焰/等离子切割",
                step_type="inhouse",
                workcenter="下料切割",
                equipment_code="EQ-FLAME",
                default_setup_min=15.0,
                default_run_min=18.0,
                default_description="中厚板数控火焰/等离子下料切割及焊前坡口处理，清渣打磨。",
            ),
            OperationPreset(
                code="OP-SHEAR-CUT",
                name="剪板机直线剪料",
                step_type="inhouse",
                workcenter="下料切割",
                equipment_code="EQ-SHEAR",
                default_setup_min=10.0,
                default_run_min=4.0,
                default_description="液压剪板机按排料尺寸剪裁直条板料，校平并去除剪切毛刺。",
            ),
            OperationPreset(
                code="OP-BEND",
                name="数控折弯成形",
                step_type="inhouse",
                workcenter="下料切割",
                equipment_code="EQ-BEND",
                default_setup_min=18.0,
                default_run_min=12.0,
                default_description="按展开图折弯线在数控折弯机上折弯成形，校验折弯角度与外形尺寸。",
            ),
            OperationPreset(
                code="OP-LATHE-MAN",
                name="普通车床粗车/修整",
                step_type="inhouse",
                workcenter="车削",
                equipment_code="EQ-LATHE-MAN",
                default_setup_min=15.0,
                default_run_min=15.0,
                default_description="平端面、粗车外圆及内孔留精加工余量，车坡口倒角并去毛刺。",
            ),
            OperationPreset(
                code="OP-LATHE-CNC",
                name="数控车床精车成形",
                step_type="inhouse",
                workcenter="车削",
                equipment_code="EQ-LATHE-CNC",
                default_setup_min=20.0,
                default_run_min=25.0,
                default_description="数控精车阶梯轴/盘套外圆、端面及基准配合孔至图纸公差与粗糙度。",
            ),
            OperationPreset(
                code="OP-LATHE-THREAD",
                name="数控车削内外螺纹",
                step_type="inhouse",
                workcenter="车削",
                equipment_code="EQ-LATHE-CNC",
                default_setup_min=20.0,
                default_run_min=15.0,
                default_description="车削退刀槽与精密内外螺纹，用螺纹通止规检验合格。",
            ),
            OperationPreset(
                code="OP-MILL-MAN",
                name="万能铣床粗铣/键槽",
                step_type="inhouse",
                workcenter="铣削/CNC",
                equipment_code="EQ-MILL-MAN",
                default_setup_min=20.0,
                default_run_min=20.0,
                default_description="万能铣床粗铣六面、端面、轴键槽或扳手扁方并倒钝去毛刺。",
            ),
            OperationPreset(
                code="OP-VMC-CNC",
                name="加工中心CNC精铣",
                step_type="inhouse",
                workcenter="铣削/CNC",
                equipment_code="EQ-VMC850",
                default_setup_min=30.0,
                default_run_min=35.0,
                default_description="立式加工中心CNC精铣外形轮廓、斜面、台阶面及精密孔系。",
            ),
            OperationPreset(
                code="OP-BORE-H7",
                name="卧式镗床精镗基准孔",
                step_type="inhouse",
                workcenter="铣削/CNC",
                equipment_code="EQ-BORING",
                default_setup_min=35.0,
                default_run_min=45.0,
                default_description="卧式数显镗床找正精镗轴承座/箱体 H7/J7 同轴基准孔系并复核同轴度。",
            ),
            OperationPreset(
                code="OP-GANTRY",
                name="大型龙门镗铣基准面",
                step_type="inhouse",
                workcenter="大型龙门镗铣",
                equipment_code="EQ-GANTRY",
                default_setup_min=60.0,
                default_run_min=120.0,
                default_description="大型焊件或重型板件上龙门铣找正，精铣安装基准面与导轨面。",
            ),
            OperationPreset(
                code="OP-DRILL-TAP",
                name="钻孔锪沉孔及攻丝",
                step_type="inhouse",
                workcenter="钻攻插槽",
                equipment_code="EQ-DRILL",
                default_setup_min=15.0,
                default_run_min=12.0,
                default_description="按图划线/钻模钻削通孔、锪平底沉孔并攻丝，锐边倒钝检验。",
            ),
            OperationPreset(
                code="OP-SLOT-KEY",
                name="插床插削内孔键槽",
                step_type="inhouse",
                workcenter="钻攻插槽",
                equipment_code="EQ-SLOTTER",
                default_setup_min=15.0,
                default_run_min=15.0,
                default_description="立式插床找正内孔基准插削键槽，用键槽塞规复检对称度与宽度。",
            ),
            OperationPreset(
                code="OP-WEDM",
                name="中走丝线切割精密型孔",
                step_type="inhouse",
                workcenter="钻攻插槽",
                equipment_code="EQ-WEDM",
                default_setup_min=20.0,
                default_run_min=30.0,
                default_description="穿丝找正，中走丝慢割精密异形孔、窄槽或淬火件键槽。",
            ),
            OperationPreset(
                code="OP-GRIND-SURF",
                name="精密平面磨削",
                step_type="inhouse",
                workcenter="精密磨削",
                equipment_code="EQ-GRIND-SURF",
                default_setup_min=25.0,
                default_run_min=25.0,
                default_description="磁力吸盘装夹精磨工作平面与导向面至 Ra1.6 及平行度公差。",
            ),
            OperationPreset(
                code="OP-GRIND-CYL",
                name="精密外圆/内圆磨削",
                step_type="inhouse",
                workcenter="精密磨削",
                equipment_code="EQ-GRIND-CYL",
                default_setup_min=25.0,
                default_run_min=30.0,
                default_description="两顶尖/芯轴装夹精磨精密配合轴颈或内孔至 Ra1.6，检同轴度。",
            ),
            OperationPreset(
                code="OP-WELD-FITUP",
                name="铆焊工装组对点焊",
                step_type="inhouse",
                workcenter="铆焊",
                equipment_code="EQ-WELD-CO2",
                default_setup_min=30.0,
                default_run_min=45.0,
                default_description="清理坡口与油污，在焊接平台上按图工装定位点焊，复核对角线与外形尺寸。",
            ),
            OperationPreset(
                code="OP-WELD-CO2",
                name="CO2气保焊满焊校形",
                step_type="inhouse",
                workcenter="铆焊",
                equipment_code="EQ-WELD-CO2",
                default_setup_min=20.0,
                default_run_min=60.0,
                default_description="分段对称施焊控制热变形，焊后机械/火焰校形并打磨焊渣飞溅。",
            ),
            OperationPreset(
                code="OP-SUB-HT",
                name="外协热处理（调质/淬火/退火）",
                step_type="subcontract_ht",
                workcenter="外协热处理",
                equipment_code=None,
                default_setup_min=0.0,
                default_run_min=0.0,
                default_description="外协热处理（调质 T235/T265、淬火 42/48HRC、高频/渗碳或去应力退火），检验硬度与变形量。",
            ),
            OperationPreset(
                code="OP-SUB-SF",
                name="外协表面处理（发蓝/镀锌/喷涂）",
                step_type="subcontract_sf",
                workcenter="外协表面处理",
                equipment_code=None,
                default_setup_min=0.0,
                default_run_min=0.0,
                default_description="成品除油除锈后外协发蓝、电镀锌、镀硬铬、喷塑或工业防锈涂装检验。",
            ),
        ]

    @classmethod
    def workshop_standard_rates(cls) -> "ShopRatesConfig":
        """Default realistic shop-floor workcenter, equipment, material, treatment & operation presets."""
        return cls(
            preset_name="车间实务工种费率",
            workcenters=cls._default_workshop_workcenters(),
            equipment_catalog=cls._default_workshop_equipment_catalog(),
            material_catalog=cls._default_workshop_material_catalog(),
            treatment_catalog=cls._default_workshop_treatment_catalog(),
            operation_presets=cls._default_operation_presets(),
            heat_treat_batch_min_rmb=80.0,
            surface_treat_batch_min_rmb=60.0,
            final_assembly_hours_per_set=28.0,
            overhead_pct=10.0,
            profit_pct=12.0,
            vat_pct=13.0,
            include_vat=True,
        )

    @classmethod
    def market_workcenter_rates(cls) -> "ShopRatesConfig":
        """Backward-compatible alias returning the default workshop standard rates."""
        return cls.workshop_standard_rates()

    @classmethod
    def factory_flat_40_rates(cls) -> "ShopRatesConfig":
        """Internal factory flat ¥40/h matching Z25-20.xlsx Sheet1 baseline rates."""
        wcs = cls._default_workshop_workcenters()
        for wc in wcs.values():
            wc.hourly_rate = 40.0
        equips = cls._default_workshop_equipment_catalog()
        for eq in equips:
            eq.hourly_rate = 40.0

        flat_mat_prices = {
            "Q235-A": 6.0,
            "Q355B": 6.4,
            "45": 6.0,
            "40Cr": 7.0,
            "42CrMo": 9.8,
            "20CrMo": 9.8,
            "Cr12MoV": 22.0,
            "GCr15": 10.5,
            "HT250": 5.0,
            "QT450": 7.5,
            "304": 17.5,
            "6061": 22.0,
            "H59": 48.0,
            "tube": 6.0,
            "welding_consumable": 12.0,
        }
        mats = cls._default_workshop_material_catalog()
        for m in mats:
            if m.code in flat_mat_prices:
                m.price_per_kg = flat_mat_prices[m.code]

        flat_treat_rates = {
            "T235": (3.0, 80.0),
            "T265": (3.2, 80.0),
            "42HRC": (5.5, 80.0),
            "48HRC": (6.5, 80.0),
            "HF52HRC": (4.8, 100.0),
            "CARB60": (8.5, 150.0),
            "去应力退火": (2.0, 80.0),
            "发蓝": (2.5, 60.0),
            "喷漆/防锈": (1.8, 60.0),
            "ZINC": (3.2, 80.0),
            "CHROME": (10.5, 150.0),
            "POWDER": (2.8, 100.0),
        }
        treats = cls._default_workshop_treatment_catalog()
        for tr in treats:
            if tr.code in flat_treat_rates:
                tr.price_per_kg, tr.batch_min_rmb = flat_treat_rates[tr.code]

        return cls(
            preset_name="工厂内部平价 ¥40/h",
            workcenters=wcs,
            equipment_catalog=equips,
            material_catalog=mats,
            treatment_catalog=treats,
            operation_presets=cls._default_operation_presets(),
            heat_treat_batch_min_rmb=80.0,
            surface_treat_batch_min_rmb=60.0,
            final_assembly_hours_per_set=28.0,
            overhead_pct=10.0,
            profit_pct=12.0,
            vat_pct=13.0,
            include_vat=True,
        )

    @classmethod
    def high_tier_outsource_rates(cls) -> "ShopRatesConfig":
        """Tier-1 external precision machining / outsourcing rate preset (¥75–¥170/h)."""
        wcs = cls._default_workshop_workcenters()
        tier1_rates = {
            "下料切割": 85.0,
            "车削": 75.0,
            "铣削/CNC": 95.0,
            "大型龙门镗铣": 160.0,
            "钻攻插槽": 75.0,
            "精密磨削": 110.0,
            "铆焊": 85.0,
            "装配调试": 80.0,
        }
        for name, rate in tier1_rates.items():
            wcs[name].hourly_rate = rate

        tier1_eq_rates = {
            "EQ-SAW": 55.0,
            "EQ-LASER": 120.0,
            "EQ-BEND": 90.0,
            "EQ-LATHE-MAN": 65.0,
            "EQ-LATHE-CNC": 85.0,
            "EQ-MILL-MAN": 75.0,
            "EQ-VMC850": 105.0,
            "EQ-GANTRY": 170.0,
            "EQ-DRILL": 60.0,
            "EQ-SLOTTER": 65.0,
            "EQ-GRIND-SURF": 95.0,
            "EQ-GRIND-CYL": 110.0,
            "EQ-WELD-CO2": 85.0,
            "EQ-ASM": 75.0,
            "EQ-FLAME": 85.0,
            "EQ-SHEAR": 65.0,
            "EQ-BORING": 135.0,
            "EQ-WEDM": 70.0,
            "EQ-TAP": 50.0,
            "EQ-TIG": 95.0,
        }
        equips = cls._default_workshop_equipment_catalog()
        for eq in equips:
            if eq.code in tier1_eq_rates:
                eq.hourly_rate = tier1_eq_rates[eq.code]

        tier1_mat_prices = {
            "Q235-A": 5.8,
            "Q355B": 6.5,
            "45": 6.8,
            "40Cr": 8.8,
            "42CrMo": 12.2,
            "20CrMo": 12.5,
            "Cr12MoV": 28.0,
            "GCr15": 13.5,
            "HT250": 9.5,
            "QT450": 11.5,
            "304": 21.5,
            "6061": 28.0,
            "H59": 60.0,
            "tube": 6.5,
            "welding_consumable": 16.0,
        }
        mats = cls._default_workshop_material_catalog()
        for m in mats:
            if m.code in tier1_mat_prices:
                m.price_per_kg = tier1_mat_prices[m.code]

        tier1_treat_rates = {
            "T235": (4.5, 120.0),
            "T265": (4.8, 120.0),
            "42HRC": (8.0, 120.0),
            "48HRC": (9.5, 120.0),
            "HF52HRC": (7.0, 150.0),
            "CARB60": (12.0, 200.0),
            "去应力退火": (3.2, 120.0),
            "发蓝": (3.5, 80.0),
            "喷漆/防锈": (2.8, 80.0),
            "ZINC": (4.8, 120.0),
            "CHROME": (15.5, 200.0),
            "POWDER": (4.2, 140.0),
        }
        treats = cls._default_workshop_treatment_catalog()
        for tr in treats:
            if tr.code in tier1_treat_rates:
                tr.price_per_kg, tr.batch_min_rmb = tier1_treat_rates[tr.code]

        return cls(
            preset_name="一线外协高配费率",
            workcenters=wcs,
            equipment_catalog=equips,
            material_catalog=mats,
            treatment_catalog=treats,
            operation_presets=cls._default_operation_presets(),
            heat_treat_batch_min_rmb=120.0,
            surface_treat_batch_min_rmb=80.0,
            final_assembly_hours_per_set=36.0,
            overhead_pct=15.0,
            profit_pct=15.0,
            vat_pct=13.0,
            include_vat=True,
        )

    def get_workcenter(self, name: str) -> WorkcenterConfig:
        if name in self.workcenters:
            return self.workcenters[name]
        return self.workcenters["铣削/CNC"]

    def get_equipment(self, code: Optional[str]) -> Optional[EquipmentPreset]:
        if not code:
            return None
        key = code.strip()
        if not key:
            return None
        for eq in self.equipment_catalog:
            if eq.code == key:
                return eq
        return None

    def find_equipment_by_name(self, name: Optional[str]) -> Optional[EquipmentPreset]:
        if not name:
            return None
        key = name.strip()
        if not key:
            return None
        for eq in self.equipment_catalog:
            if eq.name == key:
                return eq
        return None

    def default_equipment_for_workcenter(self, workcenter: str) -> Optional[EquipmentPreset]:
        key = (workcenter or "").strip()
        for eq in self.equipment_catalog:
            if eq.workcenter == key:
                return eq
        return None

    def effective_assembly_rate(self) -> float:
        asm_eq = self.get_equipment("EQ-ASM")
        if asm_eq is not None:
            return asm_eq.hourly_rate
        return self.get_workcenter("装配调试").hourly_rate

    def get_material(self, code: Optional[str]) -> Optional[MaterialPreset]:
        if not code:
            return None
        key = code.strip()
        if not key:
            return None
        for m in self.material_catalog:
            if m.code == key:
                return m
        return None

    def effective_welding_consumable_price(self) -> float:
        self.sync_catalogs()
        preset = self.get_material("welding_consumable")
        if preset is not None:
            return preset.price_per_kg
        return self.material_prices.get("welding_consumable", 14.0)

    def get_treatment(self, code: Optional[str]) -> Optional[TreatmentPreset]:
        if not code:
            return None
        key = code.strip()
        if not key:
            return None
        for tr in self.treatment_catalog:
            if tr.code == key:
                return tr
        return None

    def match_treatments(self, text: str, kind: TreatmentKind) -> List[TreatmentPreset]:
        """Match all distinct TreatmentPreset entries of the given kind referenced in text without double-counting."""
        self.sync_catalogs()
        raw = (text or "").strip()
        if not raw:
            return []
        candidates = [tr for tr in self.treatment_catalog if tr.kind == kind]
        matched: List[TreatmentPreset] = []
        seen_codes: set[str] = set()

        for tr in candidates:
            hit = _token_matches(tr.code, raw)
            if not hit:
                for kw in tr.keyword_list():
                    if _token_matches(kw, raw):
                        hit = True
                        break
            if hit and tr.code not in seen_codes:
                matched.append(tr)
                seen_codes.add(tr.code)

        # Fallback: generic "调质" without an explicit T2xx grade maps to T235 once
        if kind == "heat_treat" and "调质" in raw and not any(
            m.code.upper().startswith("T2") for m in matched
        ):
            t235 = self.get_treatment("T235")
            if t235 is not None and t235.kind == "heat_treat" and t235.code not in seen_codes:
                matched.append(t235)
                seen_codes.add(t235.code)

        return matched

    def get_operation_preset(self, code: Optional[str]) -> Optional[OperationPreset]:
        if not code:
            return None
        key = code.strip()
        if not key:
            return None
        for op in self.operation_presets:
            if op.code == key:
                return op
        return None

    @staticmethod
    def _save_catalog_json(items: List[BaseModel], path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = [item.model_dump() for item in items]
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return target

    @staticmethod
    def _load_catalog_json(
        path: str | Path,
        model_cls: Type[_CatalogModelT],
        wrapper_key: str,
        label: str,
        code_label: str,
    ) -> List[_CatalogModelT]:
        target = Path(path)
        if not target.exists():
            raise FileNotFoundError(f"{label}文件不存在: {target}")
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"读取{label} JSON 失败 ({target.name}): {exc}") from exc

        if isinstance(raw, dict) and isinstance(raw.get(wrapper_key), list):
            raw_list = raw[wrapper_key]
        elif isinstance(raw, list):
            raw_list = raw
        else:
            raise ValueError(f"{label}格式无效 ({target.name}): 期望列表或含 {wrapper_key} 字段的对象")

        if not raw_list:
            raise ValueError(f"{label}不能为空 ({target.name})")

        items: List[_CatalogModelT] = []
        seen: set[str] = set()
        for idx, entry in enumerate(raw_list, start=1):
            if not isinstance(entry, dict):
                raise ValueError(f"{label}第 {idx} 项格式无效 ({target.name}): 期望对象")
            try:
                obj = model_cls.model_validate(entry)
            except ValidationError as exc:
                raise ValueError(f"{label}第 {idx} 项校验失败 ({target.name}): {exc}") from exc
            code_val = str(getattr(obj, "code", "")).strip()
            if code_val in seen:
                raise ValueError(f"{label}存在重复{code_label}: {code_val} ({target.name})")
            seen.add(code_val)
            items.append(obj)
        return items

    def save_equipment_catalog(self, path: str | Path) -> Path:
        return self._save_catalog_json(self.equipment_catalog, path)

    @classmethod
    def load_equipment_catalog(cls, path: str | Path) -> List[EquipmentPreset]:
        return cls._load_catalog_json(
            path, EquipmentPreset, "equipment_catalog", "设备机时库", "设备编码"
        )

    def save_material_catalog(self, path: str | Path) -> Path:
        self.sync_catalogs()
        return self._save_catalog_json(self.material_catalog, path)

    @classmethod
    def load_material_catalog(cls, path: str | Path) -> List[MaterialPreset]:
        return cls._load_catalog_json(
            path, MaterialPreset, "material_catalog", "材料与毛坯单价库", "材料编码"
        )

    def save_treatment_catalog(self, path: str | Path) -> Path:
        self.sync_catalogs()
        return self._save_catalog_json(self.treatment_catalog, path)

    @classmethod
    def load_treatment_catalog(cls, path: str | Path) -> List[TreatmentPreset]:
        return cls._load_catalog_json(
            path, TreatmentPreset, "treatment_catalog", "热处理与表面处理库", "工艺代码"
        )

    def save_operation_presets(self, path: str | Path) -> Path:
        return self._save_catalog_json(self.operation_presets, path)

    @classmethod
    def load_operation_presets(cls, path: str | Path) -> List[OperationPreset]:
        return cls._load_catalog_json(
            path, OperationPreset, "operation_presets", "标准工序模板库", "模板编码"
        )

    @classmethod
    def bootstrap_default_configs(cls, config_dir: str | Path) -> List[Path]:
        """Ensure config_dir exists and create ONLY missing preset files (seeding from existing shop_rates.json when present)."""
        cdir = Path(config_dir)
        cdir.mkdir(parents=True, exist_ok=True)
        created: List[Path] = []

        rates_p = cdir / "shop_rates.json"
        if rates_p.exists():
            try:
                seed_cfg = cls.model_validate_json(rates_p.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValidationError, ValueError) as exc:
                raise ValueError(f"读取基础费率配置文件失败 ({rates_p.name}): {exc}") from exc
            seed_cfg.sync_catalogs()
        else:
            seed_cfg = cls.workshop_standard_rates()
            rates_p.write_text(seed_cfg.model_dump_json(indent=2), encoding="utf-8")
            created.append(rates_p)

        equip_p = cdir / "equipment_catalog.json"
        if not equip_p.exists():
            seed_cfg.save_equipment_catalog(equip_p)
            created.append(equip_p)

        mat_p = cdir / "material_catalog.json"
        if not mat_p.exists():
            seed_cfg.save_material_catalog(mat_p)
            created.append(mat_p)

        treat_p = cdir / "treatment_catalog.json"
        if not treat_p.exists():
            seed_cfg.save_treatment_catalog(treat_p)
            created.append(treat_p)

        op_p = cdir / "operation_presets.json"
        if not op_p.exists():
            seed_cfg.save_operation_presets(op_p)
            created.append(op_p)

        return created

    @classmethod
    def load_all_presets(
        cls,
        config_dir: str | Path,
        *,
        bootstrap: bool = True,
    ) -> "ShopRatesConfig":
        """Load shop_rates.json and cleanly overlay all 4 standalone preset catalog JSONs when present."""
        cdir = Path(config_dir)
        if bootstrap:
            cls.bootstrap_default_configs(cdir)

        rates_p = cdir / "shop_rates.json"
        if rates_p.exists():
            try:
                cfg = cls.model_validate_json(rates_p.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValidationError, ValueError) as exc:
                raise ValueError(f"读取基础费率配置文件失败 ({rates_p.name}): {exc}") from exc
        else:
            cfg = cls.workshop_standard_rates()

        equip_p = cdir / "equipment_catalog.json"
        if equip_p.exists():
            cfg.equipment_catalog = cls.load_equipment_catalog(equip_p)

        mat_p = cdir / "material_catalog.json"
        if mat_p.exists():
            cfg.material_catalog = cls.load_material_catalog(mat_p)

        treat_p = cdir / "treatment_catalog.json"
        if treat_p.exists():
            cfg.treatment_catalog = cls.load_treatment_catalog(treat_p)

        op_p = cdir / "operation_presets.json"
        if op_p.exists():
            cfg.operation_presets = cls.load_operation_presets(op_p)

        cfg.sync_catalogs()
        return cfg

    def save_all_presets(self, config_dir: str | Path) -> Dict[str, Path]:
        """Persist shop_rates.json and all 4 standalone preset library JSON files atomically in config_dir."""
        self.sync_catalogs()
        cdir = Path(config_dir)
        cdir.mkdir(parents=True, exist_ok=True)
        rates_p = cdir / "shop_rates.json"
        rates_p.write_text(self.model_dump_json(indent=2), encoding="utf-8")
        equip_p = self.save_equipment_catalog(cdir / "equipment_catalog.json")
        mat_p = self.save_material_catalog(cdir / "material_catalog.json")
        treat_p = self.save_treatment_catalog(cdir / "treatment_catalog.json")
        op_p = self.save_operation_presets(cdir / "operation_presets.json")
        return {
            "shop_rates": rates_p,
            "equipment_catalog": equip_p,
            "material_catalog": mat_p,
            "treatment_catalog": treat_p,
            "operation_presets": op_p,
        }

    def export_preset_bundle(self, path: str | Path) -> Path:
        """Export a single shareable factory baseline JSON bundle containing all 5 preset domains."""
        from mfg_quote import __version__

        self.sync_catalogs()
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        bundle = {
            "bundle_format": "mfg_quote_presets",
            "schema_version": "2.2",
            "app_version": __version__,
            "preset_name": self.preset_name,
            "rates": self.model_dump(),
        }
        target.write_text(json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8")
        return target

    @classmethod
    def import_preset_bundle(cls, path: str | Path) -> "ShopRatesConfig":
        """Import and strictly validate an all-in-one factory baseline preset bundle JSON."""
        target = Path(path)
        if not target.exists():
            raise FileNotFoundError(f"基础参数预置包文件不存在: {target}")
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"读取基础参数预置包 JSON 失败 ({target.name}): {exc}") from exc

        if not isinstance(raw, dict):
            raise ValueError(f"基础参数预置包格式无效 ({target.name}): 顶层必须为 JSON 对象")

        fmt = raw.get("bundle_format")
        if fmt is not None and fmt != "mfg_quote_presets":
            raise ValueError(f"基础参数预置包格式标识不匹配 ({target.name}): {fmt!r}")

        payload = raw.get("rates")
        if not isinstance(payload, dict) or not payload:
            raise ValueError(f"基础参数预置包缺少有效的 rates 配置段 ({target.name})")

        for key, label in (
            ("equipment_catalog", "设备与机时库"),
            ("material_catalog", "材料与毛坯单价库"),
            ("treatment_catalog", "热处理与表面处理库"),
            ("operation_presets", "标准工序模板库"),
        ):
            if key in payload and isinstance(payload[key], list) and len(payload[key]) == 0:
                raise ValueError(f"基础参数预置包中「{label}」({key}) 不能为空 ({target.name})")

        try:
            cfg = cls.model_validate(payload)
        except ValidationError as exc:
            raise ValueError(f"基础参数预置包校验失败 ({target.name}): {exc}") from exc
        cfg.sync_catalogs()
        return cfg

    @classmethod
    def load_with_equipment_overlay(
        cls,
        rates_path: str | Path,
        equip_path: Optional[str | Path] = None,
        *,
        allow_missing_rates: bool = False,
    ) -> "ShopRatesConfig":
        """Canonical loader: read shop_rates.json and overlay sibling equipment_catalog.json if present."""
        rpath = Path(rates_path)
        if rpath.exists():
            cfg = cls.model_validate_json(rpath.read_text(encoding="utf-8"))
        elif allow_missing_rates:
            cfg = cls.workshop_standard_rates()
        else:
            raise FileNotFoundError(f"尚未保存费率配置文件: {rpath}")

        epath = Path(equip_path) if equip_path is not None else (rpath.parent / "equipment_catalog.json")
        if epath.exists():
            cfg.equipment_catalog = cls.load_equipment_catalog(epath)
        return cfg

    def _material_catalog_signature(self) -> tuple:
        return (
            tuple(
                (m.code, m.name, m.category, m.keywords, m.price_per_kg, m.blank_ratio)
                for m in self.material_catalog
            ),
            tuple(sorted(self.material_prices.items())),
        )

    def resolve_material_preset(
        self,
        material: str,
        category: str = "",
        part_type: str = "",
    ) -> MaterialPreset:
        """Resolve a part's material string/category/part_type to its matching MaterialPreset without false collisions."""
        sig = self._material_catalog_signature()
        if sig != self._mat_catalog_sig:
            self.sync_catalogs()
            self._mat_catalog_sig = self._material_catalog_signature()
            self._mat_resolve_cache.clear()

        mat = (material or "").strip()
        cat = (category or "").strip()
        ptype = (part_type or "").strip()
        cache_key = (mat, cat, ptype)
        cached = self._mat_resolve_cache.get(cache_key)
        if cached is not None:
            return cached

        resolved = self._resolve_material_preset_uncached(mat, cat, ptype)
        self._mat_resolve_cache[cache_key] = resolved
        return resolved

    def _resolve_material_preset_uncached(
        self,
        mat: str,
        cat: str,
        ptype: str,
    ) -> MaterialPreset:
        if mat.lower() == "welding_consumable" or cat == "焊接辅料":
            wc_mat = self.get_material("welding_consumable") or next(
                (m for m in self.material_catalog if m.category == "焊接辅料"), None
            )
            if wc_mat is not None:
                return wc_mat

        non_weld_mats = [m for m in self.material_catalog if m.category != "焊接辅料"]
        candidates = non_weld_mats or list(self.material_catalog)

        # Structural tubes / channels (e.g. "方钢管50×50×6/Q235-A") match tube preset unless explicitly specialty alloy
        tube_preset = self.get_material("tube") or next(
            (m for m in candidates if m.category == "型材件"), None
        )
        if tube_preset is not None:
            matches_tube_kw = _token_matches(tube_preset.code, mat) or any(
                _token_matches(kw, mat) for kw in _split_keywords_cached(tube_preset.keywords)
            )
            if matches_tube_kw or ptype == "tube" or cat == "型材件":
                specialty_hit: Optional[MaterialPreset] = None
                for m in candidates:
                    if m.category == "有色金属" or "不锈钢" in m.name or m.code == "304":
                        if _token_matches(m.code, mat) or any(
                            _token_matches(kw, mat) for kw in _split_keywords_cached(m.keywords)
                        ):
                            specialty_hit = m
                            break
                if specialty_hit is not None:
                    return specialty_hit
                return tube_preset

        # Priority-scored code & keyword boundary match
        best_preset: Optional[MaterialPreset] = None
        best_score = -1
        mat_upper = mat.upper()
        for m in candidates:
            score = -1
            if mat_upper and mat_upper == m.code.upper():
                score = 1000 + len(m.code)
            elif mat and _token_matches(m.code, mat):
                score = 500 + len(m.code)
            else:
                for kw in _split_keywords_cached(m.keywords):
                    if _token_matches(kw, mat):
                        score = max(score, 200 + len(kw))
            if score > best_score:
                best_score = score
                best_preset = m

        if best_preset is not None and best_score > 0:
            return best_preset

        # Category fallback
        if "铸铁" in cat:
            cast_p = self.get_material("HT250") or next(
                (m for m in candidates if m.category == "铸铁件"), None
            )
            if cast_p is not None:
                return cast_p
        if ptype == "tube" or cat == "型材件":
            if tube_preset is not None:
                return tube_preset

        # Default steel fallback
        return (
            self.get_material("Q235-A")
            or next((m for m in candidates if m.category == "钢件"), None)
            or candidates[0]
        )

    def resolve_material_price(self, material: str, category: str = "", part_type: str = "") -> float:
        return self.resolve_material_preset(material, category, part_type).price_per_kg

    def resolve_blank_ratio(self, category: str, part_type: str = "", material: str = "") -> float:
        if part_type and part_type in self.blank_allowance_ratios:
            return self.blank_allowance_ratios[part_type]
        if category in self.blank_allowance_ratios:
            return self.blank_allowance_ratios[category]
        if material or category:
            return self.resolve_material_preset(material, category, part_type).blank_ratio
        return 1.18


class ProcessStep(BaseModel):
    """One GB/T manufacturing or subcontract routing step."""

    model_config = ConfigDict(validate_assignment=True)

    step_no: int = Field(ge=1)
    name: str
    workcenter: str
    equipment_code: Optional[str] = Field(default=None)
    equipment: str = ""
    description: str = ""
    step_type: StepType = "inhouse"
    setup_hours: float = Field(default=0.0, ge=0.0)
    run_hours_per_unit: float = Field(default=0.0, ge=0.0)
    total_hours: float = Field(default=0.0, ge=0.0)
    custom_rate_rmb_h: Optional[float] = Field(default=None, ge=0.0)
    fixed_cost_rmb: Optional[float] = Field(default=None, ge=0.0)
    cost_rmb: float = Field(default=0.0, ge=0.0)

    @property
    def setup_minutes(self) -> float:
        return round(self.setup_hours * 60.0, 1)

    @property
    def run_minutes_per_unit(self) -> float:
        return round(self.run_hours_per_unit * 60.0, 1)

    def effective_rate(self, rates: ShopRatesConfig) -> float:
        if self.step_type != "inhouse":
            return 0.0
        if self.custom_rate_rmb_h is not None:
            return self.custom_rate_rmb_h
        if self.equipment_code:
            eq = rates.get_equipment(self.equipment_code)
            if eq is not None:
                return eq.hourly_rate
        return rates.get_workcenter(self.workcenter).hourly_rate

    def rate_source_label(self, rates: ShopRatesConfig) -> str:
        if self.step_type != "inhouse":
            return "外协定额"
        if self.custom_rate_rmb_h is not None:
            return "单步覆写"
        if self.equipment_code and rates.get_equipment(self.equipment_code) is not None:
            return "设备库"
        return "工种默认"


class PartReviewOverride(BaseModel):
    """Human review status and parameter/process overrides for a single part."""

    model_config = ConfigDict(validate_assignment=True)

    review_status: ReviewStatus = "待复审"
    reviewer_note: str = ""
    custom_steps: Optional[List[ProcessStep]] = None
    blank_weight_override_kg: Optional[float] = Field(default=None, ge=0.0)
    material_price_override: Optional[float] = Field(default=None, ge=0.0)
    heat_treat_cost_override: Optional[float] = Field(default=None, ge=0.0)
    surface_treat_cost_override: Optional[float] = Field(default=None, ge=0.0)
    extra_cost_rmb: float = Field(default=0.0, ge=0.0)

    def is_empty_default(self) -> bool:
        return (
            self.review_status == "待复审"
            and not self.reviewer_note.strip()
            and self.custom_steps is None
            and self.blank_weight_override_kg is None
            and self.material_price_override is None
            and self.heat_treat_cost_override is None
            and self.surface_treat_cost_override is None
            and self.extra_cost_rmb == 0.0
        )


class PartItem(BaseModel):
    """Manufactured part row combining Excel BOM, verified JSON blueprint spec, routing, review, and costs."""

    model_config = ConfigDict(validate_assignment=True)

    drawing_no: str
    safe_id: str
    name: str
    module: str = "通用模块"
    category: str = "钢件"
    material: str = "Q235-A"
    qty: int = Field(default=1, ge=1)
    is_weldment_parent: bool = False
    parent_drawing_no: Optional[str] = None

    nominal_weight_kg: float = Field(default=0.0, ge=0.0)
    verified_weight_kg: Optional[float] = Field(default=None, ge=0.0)
    blank_spec: str = ""
    blank_hint: str = ""
    blank_weight_kg: float = Field(default=0.0, ge=0.0)
    material_unit_price: float = Field(default=0.0, ge=0.0)

    orig_hours: Optional[float] = None
    orig_mat_cost: Optional[float] = None
    orig_mach_cost: Optional[float] = None
    orig_total_cost: Optional[float] = None

    features_summary: str = ""
    tolerances: str = ""
    roughness: str = "Ra12.5"
    heat_treatment: str = ""
    surface_finish: str = ""
    upright_image: Optional[str] = None
    raw_spec_path: Optional[str] = None

    process_steps: List[ProcessStep] = Field(default_factory=list)
    custom_override_steps: Optional[List[ProcessStep]] = None

    # Human review state & override indicators
    review_status: ReviewStatus = "待复审"
    reviewer_note: str = ""
    blank_weight_overridden: bool = False
    material_price_overridden: bool = False
    heat_treat_overridden: bool = False
    surface_treat_overridden: bool = False
    extra_cost_rmb: float = Field(default=0.0, ge=0.0)

    # Calculated cost breakdown (for batch = qty * batch_sets)
    material_cost: float = 0.0
    machining_cost: float = 0.0
    welding_cost: float = 0.0
    heat_treat_cost: float = 0.0
    surface_treat_cost: float = 0.0
    unit_cost: float = 0.0
    batch_cost: float = 0.0
    orig_diff: float = 0.0

    # Structured ingestion & validation metadata
    excel_row: Optional[int] = None
    orig_unit_mat_price: Optional[float] = None
    orig_process_type: str = ""
    orig_remarks: str = ""
    orig_hours_raw: Optional[str] = None
    orig_formula_i: Optional[str] = None
    orig_formula_j: Optional[str] = None
    sheet2_weight_kg: Optional[float] = None
    sheet2_mat_cost: Optional[float] = None
    missing_in_sheet2: bool = False
    typo_normalized_from: Optional[str] = None

    part_type: str = ""
    part_subtype: str = ""
    geometry_dims: Dict[str, float] = Field(default_factory=dict)
    tech_notes: List[str] = Field(default_factory=list)
    verification_notes: str = ""
    has_json_spec: bool = False
    has_post_weld_deferred_features: bool = False
    post_weld_deferred_notes: str = ""
    explicit_heat_treat_in_json: bool = False
    explicit_surface_treat_in_json: bool = False

    # Unified workbench bridge metadata (backward-compatible defaults)
    weight_source: str = ""
    spec_category: str = ""
    module_group: str = ""
    tags: List[str] = Field(default_factory=list)
    has_3d_model: bool = False
    blueprint_path: Optional[str] = None
    included_in_cost: bool = True

    @model_validator(mode="after")
    def _sync_blueprint_image_paths(self) -> "PartItem":
        if self.blueprint_path and not self.upright_image:
            object.__setattr__(self, "upright_image", self.blueprint_path)
        elif self.upright_image and not self.blueprint_path:
            object.__setattr__(self, "blueprint_path", self.upright_image)
        return self

    @property
    def effective_weight_kg(self) -> float:
        if self.verified_weight_kg is not None and self.verified_weight_kg > 0:
            return self.verified_weight_kg
        if self.nominal_weight_kg > 0:
            return self.nominal_weight_kg
        if self.sheet2_weight_kg is not None and self.sheet2_weight_kg > 0:
            return self.sheet2_weight_kg
        return 0.0

    @property
    def total_process_hours(self) -> float:
        return round(
            sum(step.total_hours for step in self.process_steps if step.step_type == "inhouse"),
            3,
        )

    @property
    def route_summary(self) -> str:
        if not self.process_steps:
            return "-"
        short_map = {
            "下料切割": "下料",
            "车削": "车削",
            "铣削/CNC": "铣/CNC",
            "大型龙门镗铣": "龙门铣",
            "钻攻插槽": "钻攻/插",
            "精密磨削": "磨削",
            "铆焊": "铆焊",
            "装配调试": "装配",
            "外协热处理": "热处理",
            "外协表面处理": "表面处理",
        }
        tokens: List[str] = []
        for st in self.process_steps:
            if st.step_type == "subcontract_ht":
                lbl = self.heat_treatment or "热处理"
            elif st.step_type == "subcontract_sf":
                lbl = self.surface_finish or "表面处理"
            else:
                lbl = short_map.get(st.workcenter, st.workcenter)
            if not tokens or tokens[-1] != lbl:
                tokens.append(lbl)
        return " → ".join(tokens)


class PurchasedItem(BaseModel):
    """Purchased component or standard fastener item."""

    model_config = ConfigDict(validate_assignment=True)

    code: str
    name: str
    spec: str = ""
    category: str = "外购件"
    qty: int = Field(default=1, ge=1)
    unit_price_rmb: float = Field(default=0.0, ge=0.0)
    total_price_rmb: float = Field(default=0.0, ge=0.0)
    lead_days: float = Field(default=3.0, ge=0.0)
    supplier_note: str = ""

    def recompute_total(self) -> float:
        self.total_price_rmb = round(self.qty * self.unit_price_rmb, 2)
        return self.total_price_rmb


class AuditFinding(BaseModel):
    """Structured original-sheet validation finding."""

    severity: Literal["CRITICAL", "WARNING", "INFO"]
    drawing_no: str
    category: str
    description: str
    financial_impact_rmb: float = 0.0


class ScheduleStage(BaseModel):
    """One phase of the 5-stage critical path Gantt schedule."""

    stage_no: int
    name: str
    start_day: float
    duration_days: float
    end_day: float
    workcenters: List[str] = Field(default_factory=list)
    description: str = ""
    is_critical: bool = True


class WorkcenterLoad(BaseModel):
    """Aggregated load & utilization metrics for a shop workcenter."""

    workcenter: str
    total_hours: float = 0.0
    machine_count: int = 1
    daily_hours: float = 8.0
    efficiency: float = 0.85
    effective_daily_capacity_h: float = 6.8
    load_days: float = 0.0
    utilization_pct: float = 0.0
    is_bottleneck: bool = False
    total_cost_rmb: float = 0.0


class CostingScheme(BaseModel):
    """Named costing scheme specifying which parts are excluded from total cost and schedule."""

    model_config = ConfigDict(validate_assignment=True)

    scheme_id: str = Field(description="Unique non-empty scheme identifier (e.g. 'default', 'sch_<hex>').")
    name: str = Field(description="Display name of the costing scheme.")
    excluded_drawing_nos: List[str] = Field(
        default_factory=list,
        description="Drawing numbers excluded from total cost, schedule, and batch-minimum pooling.",
    )
    notes: str = Field(default="", description="Optional engineering or commercial notes.")

    @field_validator("scheme_id", mode="before")
    @classmethod
    def _validate_scheme_id(cls, value: object) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("核算方案ID不能为空")
        return text

    @field_validator("name", mode="before")
    @classmethod
    def _validate_name(cls, value: object) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("核算方案名称不能为空")
        return text

    @field_validator("excluded_drawing_nos", mode="before")
    @classmethod
    def _normalize_excluded_drawing_nos(cls, value: object) -> List[str]:
        if value is None:
            return []
        if isinstance(value, str):
            items: List[object] = [value]
        else:
            items = list(value)  # type: ignore[arg-type]
        cleaned: List[str] = []
        seen: set[str] = set()
        for raw in items:
            dno = str(raw or "").strip()
            if dno and dno not in seen:
                seen.add(dno)
                cleaned.append(dno)
        return cleaned

    @field_validator("notes", mode="before")
    @classmethod
    def _normalize_notes(cls, value: object) -> str:
        return str(value or "").strip()


class ProjectAnalysisResult(BaseModel):
    """Complete end-to-end process planning, cost quote, review, validation, and schedule snapshot."""

    project_name: str = "板式送料机 Z25-20"
    bom_path: str = ""
    specs_dir: str = ""
    rates: ShopRatesConfig = Field(default_factory=ShopRatesConfig.workshop_standard_rates)

    parts: List[PartItem] = Field(default_factory=list)
    purchased_items: List[PurchasedItem] = Field(default_factory=list)
    audit_findings: List[AuditFinding] = Field(default_factory=list)
    workcenter_loads: List[WorkcenterLoad] = Field(default_factory=list)
    schedule_stages: List[ScheduleStage] = Field(default_factory=list)

    # Summary KPIs (reflecting rates.batch_sets)
    active_scheme_id: str = "default"
    active_scheme_name: str = "默认全套方案"
    total_part_types: int = 0
    included_part_types: int = 0
    excluded_part_types: int = 0
    total_piece_count: int = 0
    specs_verified_count: int = 0
    reviewed_part_count: int = 0
    adjusted_part_count: int = 0
    flagged_part_count: int = 0
    total_net_weight_kg: float = 0.0
    total_blank_weight_kg: float = 0.0

    total_hours: float = 0.0
    total_material_cost: float = 0.0
    total_machining_cost: float = 0.0
    total_welding_cost: float = 0.0
    total_heat_treat_cost: float = 0.0
    total_surface_treat_cost: float = 0.0
    total_extra_cost: float = 0.0
    self_made_cost: float = 0.0

    final_assembly_hours: float = 0.0
    final_assembly_cost: float = 0.0
    purchased_cost: float = 0.0

    direct_cost_subtotal: float = 0.0
    overhead_cost: float = 0.0
    profit_cost: float = 0.0
    subtotal_excl_vat: float = 0.0
    vat_cost: float = 0.0
    grand_total_quote: float = 0.0
    unit_machine_quote: float = 0.0

    orig_bom_reported_total: float = 0.0
    orig_bom_diff: float = 0.0
    audit_total_financial_impact: float = 0.0

    bottleneck_workcenter: str = WORKCENTER_ORDER[0]
    total_working_days: float = 0.0
    total_calendar_days: int = 0
