"""Persistent application configuration."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, List

CONFIG_PATH = Path.home() / ".bp2sw_gui_config.json"

AI_ENGINES: Dict[str, str] = {
    "antigravity_cli": "Antigravity 自动并发 (订阅套餐·免粘贴)",
    "antigravity_bridge": "Antigravity 对话协作 (手动触发桥接)",
    "gemini_api": "Gemini API Key (Google AI Studio)",
}

AVAILABLE_GEMINI_MODELS: List[str] = [
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-helium",
    "gemini-3.5-flash-lite",
]

AVAILABLE_AGY_MODELS: List[str] = [
    "gemini-4-neon-medium",
    "gemini-4-neon-high",
    "gemini-4-carbon-high",
    "gemini-helium-medium",
    "gemini-helium-high",
    "gemini-4-hydrogen-medium",
    "",
]

AVAILABLE_RESOLUTIONS: List[str] = ["high", "ultra_high", "medium", "low"]
AVAILABLE_THINKING_LEVELS: List[str] = ["medium", "high", "low", "minimal"]


@dataclass
class AppConfig:
    ai_engine: str = "antigravity_cli"
    agy_cli_path: str = str(Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe")
    agy_model: str = ""
    agy_effort: str = "high"

    gemini_api_key: str = ""
    gemini_base_url: str = ""
    http_proxy: str = ""
    gemini_model: str = "gemini-4-neon"
    qa_model: str = "gemini-helium"
    media_resolution: str = "high"
    thinking_level: str = "medium"
    max_gemini_workers: int = 4
    timeout_ms: int = 180000
    auto_build_sw_after_analyze: bool = False
    auto_qa_after_sw: bool = False
    auto_check_updates: bool = True
    auto_repair_script_retries: int = 2

    output_dir: str = str(
        Path.home() / "Documents" / "Blueprint2SolidWorks_Output"
    )
    use_type_subfolders: bool = True
    parts_output_dir: str = ""
    drawings_output_dir: str = ""
    export_sldprt: bool = True
    export_step: bool = False
    export_slddrw: bool = True
    export_pdf: bool = True
    export_dwg: bool = False
    export_progress_xlsx: bool = True

    part_template: str = r"C:\ProgramData\SolidWorks\SOLIDWORKS 2025\templates\gb_part.prtdot"
    drawing_a3_template: str = r"C:\ProgramData\SolidWorks\SOLIDWORKS 2025\templates\gb_a3.drwdot"
    drawing_a4_template: str = r"C:\ProgramData\SolidWorks\SOLIDWORKS 2025\templates\gb_a4.drwdot"
    machine_model_default: str = "DEMO-100"
    last_import_dir: str = str(Path.home() / "Documents")

    def resolve_parts_dir(self) -> Path:
        if self.parts_output_dir.strip():
            return Path(self.parts_output_dir.strip())
        base = Path(self.output_dir)
        return (base / "01_零件_Parts") if self.use_type_subfolders else base

    def resolve_drawings_dir(self) -> Path:
        if self.drawings_output_dir.strip():
            return Path(self.drawings_output_dir.strip())
        base = Path(self.output_dir)
        return (base / "03_工程图_Drawings") if self.use_type_subfolders else base

    def export_summary_text(self) -> str:
        types = []
        if self.export_sldprt or self.export_slddrw:
            types.append("SLDPRT")
        if self.export_step:
            types.append("STEP")
        if self.export_slddrw:
            types.append("SLDDRW")
        if self.export_pdf:
            types.append("PDF")
        if self.export_dwg:
            types.append("DWG")
        return "+".join(types) if types else "仅预览"

    def resolve_api_key(self) -> str:
        return (
            self.gemini_api_key.strip()
            or os.environ.get("GEMINI_API_KEY", "").strip()
            or os.environ.get("GOOGLE_API_KEY", "").strip()
        )

    @classmethod
    def load(cls) -> "AppConfig":
        if CONFIG_PATH.exists():
            try:
                data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                valid = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
                return cls(**valid)
            except Exception:
                pass
        return cls()

    def save(self) -> None:
        CONFIG_PATH.write_text(
            json.dumps(asdict(self), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
