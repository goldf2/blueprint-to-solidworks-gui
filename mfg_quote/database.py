"""Local SQLite master database for multi-project process records, quote snapshots, presets, and historical reuse."""

from __future__ import annotations

from contextlib import contextmanager
import datetime as _dt
import json
import logging
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any, Dict, Iterator, List, Optional, Tuple

from pydantic import BaseModel, Field, ValidationError

from mfg_quote.models import (
    CostingScheme,
    PartReviewOverride,
    ProcessStep,
    ProjectAnalysisResult,
    ShopRatesConfig,
)

logger = logging.getLogger(__name__)


def _default_costing_schemes() -> List[CostingScheme]:
    return [CostingScheme(scheme_id="default", name="默认全套方案")]

SCHEMA_VERSION = 1
_SQLITE_MAGIC = b"SQLite format 3\x00"
_DB_FILE_EXTS = (".db", ".sqlite")
_IMPORT_EXPORT_EXTS = (".db", ".sqlite", ".json")
_REQUIRED_TABLES = frozenset({"projects", "part_process_records", "quote_snapshots"})

_WORKCENTER_SHORT_MAP: Dict[str, str] = {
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


class ProjectRecord(BaseModel):
    """Persisted project summary record in the local SQLite master database."""

    id: int
    project_key: str
    project_name: str
    bom_path: str = ""
    specs_dir: str = ""
    blueprints_dir: str = ""
    drawing_root_dir: str = ""
    preset_name: str = ""
    total_parts: int = 0
    reviewed_parts: int = 0
    adjusted_parts: int = 0
    flagged_parts: int = 0
    self_made_cost: float = 0.0
    purchased_cost: float = 0.0
    grand_total_quote: float = 0.0
    total_hours: float = 0.0
    created_at: str
    updated_at: str


class QuoteSnapshotRecord(BaseModel):
    """Immutable timestamped quotation snapshot tied to a project."""

    id: int
    project_id: int
    snapshot_label: str
    preset_name: str = ""
    batch_sets: int = 1
    self_made_cost: float = 0.0
    purchased_cost: float = 0.0
    final_assembly_cost: float = 0.0
    direct_cost_subtotal: float = 0.0
    grand_total_quote: float = 0.0
    total_hours: float = 0.0
    reviewed_parts: int = 0
    total_parts: int = 0
    notes: str = ""
    summary_json: str = "{}"
    created_at: str


class HistoricalPartMatch(BaseModel):
    """Ranked historical part process record returned for cross-project reuse."""

    source_project_name: str
    source_project_key: str
    drawing_no: str
    part_name: str
    material: str = ""
    category: str = ""
    net_weight_kg: float = 0.0
    review_status: str = "待复审"
    reviewer_note: str = ""
    route_summary: str = "-"
    total_hours: float = 0.0
    unit_cost: float = 0.0
    batch_cost: float = 0.0
    process_steps: List[ProcessStep] = Field(default_factory=list)
    override: Optional[PartReviewOverride] = None
    updated_at: str = ""
    match_score: float = 0.0


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="microseconds")


def parse_iso_timestamp(ts: Optional[str]) -> Optional[_dt.datetime]:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime, or None."""
    if not ts or not isinstance(ts, str):
        return None
    raw = ts.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = _dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=_dt.timezone.utc)
    return dt.astimezone(_dt.timezone.utc)


def _is_newer_iso(candidate_iso: Optional[str], existing_iso: Optional[str]) -> bool:
    cand_dt = parse_iso_timestamp(candidate_iso)
    exist_dt = parse_iso_timestamp(existing_iso)
    if cand_dt is not None and exist_dt is not None:
        return cand_dt > exist_dt
    if cand_dt is not None and exist_dt is None:
        return True
    if cand_dt is None and exist_dt is not None:
        return False
    return str(candidate_iso or "") > str(existing_iso or "")


def _validate_local_file_path(
    path: Path | str,
    *,
    allowed_exts: Optional[Tuple[str, ...]] = None,
    must_exist: bool = False,
) -> Path:
    raw = str(path or "").strip()
    if not raw or "\x00" in raw:
        raise ValueError(f"无效的空路径或包含非法字符: {path!r}")
    if raw.startswith(("\\\\", "//", "\\/", "/\\")):
        raise ValueError(f"不允许使用网络 UNC 路径作为本地数据库文件: {path!r}")
    p = Path(raw)
    if p.drive.startswith(("\\\\", "//")):
        raise ValueError(f"不允许使用网络驱动器路径作为本地数据库文件: {path!r}")
    if p.exists() and p.is_dir():
        raise ValueError(f"目标路径是文件夹而非文件: {p}")
    if allowed_exts is not None and p.suffix.lower() not in allowed_exts:
        ext_list = " / ".join(allowed_exts)
        raise ValueError(f"不支持的文件扩展名 {p.suffix!r}，仅支持: {ext_list}")
    if must_exist:
        if not p.exists():
            raise ValueError(f"数据库文件不存在: {p}")
        if not p.is_file():
            raise ValueError(f"目标不是常规文件: {p}")
        resolved = p.resolve()
        if str(resolved).startswith(("\\\\", "//", "\\/", "/\\")):
            raise ValueError(f"不允许通过符号链接指向网络 UNC 路径: {p}")
        if allowed_exts is not None and resolved.suffix.lower() not in allowed_exts:
            ext_list = " / ".join(allowed_exts)
            raise ValueError(f"链接目标扩展名不受支持 ({resolved.suffix!r})，仅支持: {ext_list}")
    return p


def canonical_project_key(
    bom_path: Optional[Path],
    drawing_root_dir: Optional[Path],
) -> str:
    """Return a normalized lowercase resolved path string uniquely identifying a project."""
    target = bom_path if bom_path is not None else drawing_root_dir
    if target is None:
        return ""
    raw = str(target).strip()
    if not raw or "\x00" in raw:
        return ""
    try:
        resolved = Path(raw).resolve()
    except OSError:
        resolved = Path(os.path.abspath(raw))
    return str(resolved).replace("\\", "/").lower()


def _format_ascii_route_summary(
    steps: List[ProcessStep],
    heat_treatment: str = "",
    surface_finish: str = "",
) -> str:
    if not steps:
        return "-"
    tokens: List[str] = []
    for st in steps:
        if st.step_type == "subcontract_ht":
            lbl = heat_treatment or "热处理"
        elif st.step_type == "subcontract_sf":
            lbl = surface_finish or "表面处理"
        else:
            lbl = _WORKCENTER_SHORT_MAP.get(st.workcenter, st.workcenter)
        if not tokens or tokens[-1] != lbl:
            tokens.append(lbl)
    return " -> ".join(tokens)


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _build_snapshot_summary(result: ProjectAnalysisResult) -> str:
    payload = {
        "project_name": result.project_name,
        "preset_name": result.rates.preset_name,
        "batch_sets": result.rates.batch_sets,
        "include_vat": result.rates.include_vat,
        "overhead_pct": result.rates.overhead_pct,
        "profit_pct": result.rates.profit_pct,
        "vat_pct": result.rates.vat_pct,
        "total_part_types": result.total_part_types,
        "total_piece_count": result.total_piece_count,
        "reviewed_part_count": result.reviewed_part_count,
        "adjusted_part_count": result.adjusted_part_count,
        "flagged_part_count": result.flagged_part_count,
        "total_hours": result.total_hours,
        "total_material_cost": result.total_material_cost,
        "total_machining_cost": result.total_machining_cost,
        "total_welding_cost": result.total_welding_cost,
        "total_heat_treat_cost": result.total_heat_treat_cost,
        "total_surface_treat_cost": result.total_surface_treat_cost,
        "total_extra_cost": result.total_extra_cost,
        "self_made_cost": result.self_made_cost,
        "final_assembly_cost": result.final_assembly_cost,
        "purchased_cost": result.purchased_cost,
        "direct_cost_subtotal": result.direct_cost_subtotal,
        "overhead_cost": result.overhead_cost,
        "profit_cost": result.profit_cost,
        "subtotal_excl_vat": result.subtotal_excl_vat,
        "vat_cost": result.vat_cost,
        "grand_total_quote": result.grand_total_quote,
        "unit_machine_quote": result.unit_machine_quote,
        "bottleneck_workcenter": result.bottleneck_workcenter,
        "total_working_days": result.total_working_days,
        "total_calendar_days": result.total_calendar_days,
    }
    return json.dumps(payload, ensure_ascii=False)


def _atomic_write_json(target: Path, data: Any) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp_path: Optional[Path] = None
    try:
        fd, raw_tmp = tempfile.mkstemp(
            prefix=f".{target.stem}_",
            suffix=".tmp",
            dir=str(target.parent),
        )
        tmp_path = Path(raw_tmp)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
        return target
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _parse_validated_steps(raw_json: str, *, context: str) -> List[ProcessStep]:
    try:
        parsed = json.loads(raw_json)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{context} 工序 JSON 损坏: {exc}") from exc
    if not isinstance(parsed, list):
        raise ValueError(f"{context} 工序 JSON 格式无效（期望列表）")
    try:
        return [ProcessStep.model_validate(item) for item in parsed]
    except ValidationError as exc:
        raise ValueError(f"{context} 工序数据校验失败: {exc}") from exc


def _parse_validated_override(raw_json: Optional[str], *, context: str) -> Optional[PartReviewOverride]:
    if raw_json is None or not str(raw_json).strip():
        return None
    try:
        return PartReviewOverride.model_validate_json(raw_json)
    except (ValidationError, ValueError) as exc:
        raise ValueError(f"{context} 复审调参 JSON 校验失败: {exc}") from exc


class ProcessDatabase:
    """SQLite master database storing projects, part process records, quote snapshots, and equipment/shop presets."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path: Path = _validate_local_file_path(db_path)
        self._init_schema()

    @classmethod
    def create_new_database(cls, target_path: Path | str) -> "ProcessDatabase":
        """Create and initialize a brand-new SQLite equipment-and-parts database at target_path."""
        target = _validate_local_file_path(target_path, allowed_exts=_DB_FILE_EXTS, must_exist=False)
        target.parent.mkdir(parents=True, exist_ok=True)
        for stale in (
            target,
            target.with_name(target.name + "-wal"),
            target.with_name(target.name + "-shm"),
        ):
            if stale.exists():
                if stale.is_dir():
                    raise ValueError(f"目标路径被目录占用: {stale}")
                stale.unlink()
        return cls(target)

    @classmethod
    def open_existing_database(cls, target_path: Path | str) -> "ProcessDatabase":
        """Validate schema strictly via read-only probe BEFORE opening an existing local SQLite database."""
        target = _validate_local_file_path(target_path, allowed_exts=_DB_FILE_EXTS, must_exist=True)
        cls._verify_sqlite_file_header(target)

        probe_conn: Optional[sqlite3.Connection] = None
        try:
            ro_uri = f"{target.resolve().as_uri()}?mode=ro"
            probe_conn = sqlite3.connect(ro_uri, uri=True, timeout=10.0)
            tables = {
                str(row[0])
                for row in probe_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
        except sqlite3.DatabaseError as exc:
            raise ValueError(f"无法读取或解析 SQLite 数据库 ({target.name}): {exc}") from exc
        finally:
            if probe_conn is not None:
                probe_conn.close()

        missing = _REQUIRED_TABLES - tables
        if missing:
            raise ValueError(f"数据库缺少必要数据表: {sorted(missing)} ({target.name})")
        return cls(target)

    @staticmethod
    def _verify_sqlite_file_header(path: Path) -> None:
        try:
            with open(path, "rb") as fh:
                header = fh.read(16)
        except OSError as exc:
            raise ValueError(f"无法读取数据库文件 ({path.name}): {exc}") from exc
        if len(header) < 16 or header != _SQLITE_MAGIC:
            raise ValueError(f"文件不是有效的 SQLite 3 数据库: {path.name}")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=5000;")
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        if self.db_path.exists() and self.db_path.stat().st_size > 0:
            self._verify_sqlite_file_header(self.db_path)
        try:
            with self._connect() as conn:
                with conn:
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS schema_meta (
                            version INTEGER PRIMARY KEY
                        )
                        """
                    )
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS projects (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            project_key TEXT UNIQUE NOT NULL,
                            project_name TEXT NOT NULL,
                            bom_path TEXT,
                            specs_dir TEXT,
                            blueprints_dir TEXT,
                            drawing_root_dir TEXT,
                            preset_name TEXT,
                            total_parts INTEGER,
                            reviewed_parts INTEGER,
                            adjusted_parts INTEGER,
                            flagged_parts INTEGER,
                            self_made_cost REAL,
                            purchased_cost REAL,
                            grand_total_quote REAL,
                            total_hours REAL,
                            created_at TEXT NOT NULL,
                            updated_at TEXT NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS part_process_records (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                            drawing_no TEXT NOT NULL,
                            part_name TEXT NOT NULL,
                            module TEXT,
                            category TEXT,
                            material TEXT,
                            part_type TEXT,
                            qty INTEGER,
                            net_weight_kg REAL,
                            blank_weight_kg REAL,
                            material_unit_price REAL,
                            heat_treatment TEXT,
                            surface_finish TEXT,
                            tolerances TEXT,
                            features_summary TEXT,
                            review_status TEXT NOT NULL,
                            reviewer_note TEXT,
                            process_steps_json TEXT NOT NULL,
                            override_json TEXT,
                            total_hours REAL,
                            material_cost REAL,
                            machining_cost REAL,
                            welding_cost REAL,
                            heat_treat_cost REAL,
                            surface_treat_cost REAL,
                            extra_cost_rmb REAL,
                            unit_cost REAL,
                            batch_cost REAL,
                            updated_at TEXT NOT NULL,
                            UNIQUE(project_id, drawing_no)
                        )
                        """
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_part_records_drawing_no ON part_process_records(drawing_no)"
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_part_records_part_name ON part_process_records(part_name)"
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_part_records_mat_cat ON part_process_records(material, category)"
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_part_records_review_status ON part_process_records(review_status)"
                    )
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS quote_snapshots (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                            snapshot_label TEXT NOT NULL,
                            preset_name TEXT,
                            batch_sets INTEGER,
                            self_made_cost REAL,
                            purchased_cost REAL,
                            final_assembly_cost REAL,
                            direct_cost_subtotal REAL,
                            grand_total_quote REAL,
                            total_hours REAL,
                            reviewed_parts INTEGER,
                            total_parts INTEGER,
                            notes TEXT,
                            summary_json TEXT NOT NULL,
                            created_at TEXT NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_snapshots_project_created ON quote_snapshots(project_id, created_at DESC)"
                    )
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS db_presets (
                            key TEXT PRIMARY KEY,
                            payload_json TEXT NOT NULL,
                            updated_at TEXT NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS project_costing_schemes (
                            project_key TEXT PRIMARY KEY,
                            active_scheme_id TEXT NOT NULL,
                            schemes_json TEXT NOT NULL,
                            updated_at TEXT NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        "INSERT OR IGNORE INTO schema_meta(version) VALUES (?)",
                        (SCHEMA_VERSION,),
                    )
        except sqlite3.DatabaseError as exc:
            raise ValueError(f"初始化 SQLite 数据库失败 ({self.db_path.name}): {exc}") from exc

    def checkpoint(self) -> None:
        """Flush WAL frames into the main .db file so it is immediately self-contained and copyable."""
        with self._connect() as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")

    # ------------------------------------------------------------------
    # Equipment / Shop Rates Presets Snapshot (db_presets)
    # ------------------------------------------------------------------
    def save_presets_snapshot(self, rates: ShopRatesConfig) -> None:
        """Persist the full ShopRatesConfig (equipment, materials, treatments, operations, rates) in db_presets."""
        rates.sync_catalogs()
        now_iso = _utc_now_iso()
        payload_json = rates.model_dump_json()
        with self._connect() as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO db_presets (key, payload_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        payload_json = excluded.payload_json,
                        updated_at = excluded.updated_at
                    """,
                    ("shop_rates", payload_json, now_iso),
                )

    def load_presets_snapshot(self) -> Optional[ShopRatesConfig]:
        """Load and validate the persisted ShopRatesConfig snapshot from db_presets if present."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM db_presets WHERE key = ?",
                ("shop_rates",),
            ).fetchone()
        if row is None:
            return None
        try:
            cfg = ShopRatesConfig.model_validate_json(row["payload_json"])
        except (ValidationError, ValueError) as exc:
            raise ValueError(f"数据库设备与基础参数快照损坏 ({self.db_path.name}): {exc}") from exc
        cfg.sync_catalogs()
        return cfg

    # ------------------------------------------------------------------
    # Per-Project Costing Schemes (project_costing_schemes)
    # ------------------------------------------------------------------
    def load_project_costing_schemes(
        self, project_key: str
    ) -> Tuple[List[CostingScheme], str]:
        """Load persisted costing schemes for project_key, falling back cleanly to default."""
        key = str(project_key or "").strip()
        if not key:
            return _default_costing_schemes(), "default"
        with self._connect() as conn:
            row = conn.execute(
                "SELECT active_scheme_id, schemes_json FROM project_costing_schemes WHERE project_key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return _default_costing_schemes(), "default"

        raw_json = str(row["schemes_json"] or "")
        raw_active = str(row["active_scheme_id"] or "").strip()
        try:
            parsed = json.loads(raw_json)
            if not isinstance(parsed, list) or not parsed:
                raise ValueError("schemes_json 必须为非空数组")
            loaded: List[CostingScheme] = []
            seen_ids: set[str] = set()
            for item in parsed:
                sch = CostingScheme.model_validate(item)
                if sch.scheme_id in seen_ids:
                    logger.warning(
                        "Duplicate costing scheme_id %r ignored for project %r",
                        sch.scheme_id,
                        key,
                    )
                    continue
                seen_ids.add(sch.scheme_id)
                loaded.append(sch)
            if not loaded:
                raise ValueError("schemes_json 不包含任何有效核算方案")
        except (TypeError, json.JSONDecodeError, ValidationError, ValueError) as exc:
            logger.warning(
                "Corrupt project_costing_schemes for project %r; falling back to default: %s",
                key,
                exc,
            )
            return _default_costing_schemes(), "default"

        valid_ids = {s.scheme_id for s in loaded}
        if raw_active not in valid_ids:
            logger.warning(
                "Active costing scheme_id %r not found for project %r; falling back to %r",
                raw_active,
                key,
                loaded[0].scheme_id,
            )
            return loaded, loaded[0].scheme_id
        return loaded, raw_active

    def save_project_costing_schemes(
        self,
        project_key: str,
        schemes: List[CostingScheme],
        active_scheme_id: str,
    ) -> None:
        """Validate, deduplicate, and atomically persist costing schemes for project_key."""
        key = str(project_key or "").strip()
        if not key:
            raise ValueError("project_key 不能为空")
        if not schemes:
            raise ValueError("核算方案列表不能为空")

        deduped: List[CostingScheme] = []
        seen_ids: set[str] = set()
        for item in schemes:
            sch = CostingScheme.model_validate(item)
            if sch.scheme_id in seen_ids:
                logger.warning(
                    "Duplicate costing scheme_id %r skipped on save for project %r",
                    sch.scheme_id,
                    key,
                )
                continue
            seen_ids.add(sch.scheme_id)
            deduped.append(sch)
        if not deduped:
            raise ValueError("核算方案列表去重后为空")

        clean_active = str(active_scheme_id or "").strip()
        if clean_active not in seen_ids:
            raise ValueError(f"当前激活的核算方案 ID 不存在于方案列表中: {active_scheme_id!r}")

        payload_json = json.dumps(
            [s.model_dump() for s in deduped],
            ensure_ascii=False,
        )
        now_iso = _utc_now_iso()
        with self._connect() as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO project_costing_schemes (
                        project_key, active_scheme_id, schemes_json, updated_at
                    ) VALUES (?, ?, ?, ?)
                    ON CONFLICT(project_key) DO UPDATE SET
                        active_scheme_id = excluded.active_scheme_id,
                        schemes_json = excluded.schemes_json,
                        updated_at = excluded.updated_at
                    """,
                    (key, clean_active, payload_json, now_iso),
                )

    # ------------------------------------------------------------------
    # Projects, Part Process Records & Quote Snapshots
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_project(row: sqlite3.Row) -> ProjectRecord:
        return ProjectRecord(
            id=int(row["id"]),
            project_key=str(row["project_key"]),
            project_name=str(row["project_name"]),
            bom_path=str(row["bom_path"] or ""),
            specs_dir=str(row["specs_dir"] or ""),
            blueprints_dir=str(row["blueprints_dir"] or ""),
            drawing_root_dir=str(row["drawing_root_dir"] or ""),
            preset_name=str(row["preset_name"] or ""),
            total_parts=int(row["total_parts"] or 0),
            reviewed_parts=int(row["reviewed_parts"] or 0),
            adjusted_parts=int(row["adjusted_parts"] or 0),
            flagged_parts=int(row["flagged_parts"] or 0),
            self_made_cost=float(row["self_made_cost"] or 0.0),
            purchased_cost=float(row["purchased_cost"] or 0.0),
            grand_total_quote=float(row["grand_total_quote"] or 0.0),
            total_hours=float(row["total_hours"] or 0.0),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def _row_to_snapshot(row: sqlite3.Row) -> QuoteSnapshotRecord:
        return QuoteSnapshotRecord(
            id=int(row["id"]),
            project_id=int(row["project_id"]),
            snapshot_label=str(row["snapshot_label"]),
            preset_name=str(row["preset_name"] or ""),
            batch_sets=int(row["batch_sets"] or 1),
            self_made_cost=float(row["self_made_cost"] or 0.0),
            purchased_cost=float(row["purchased_cost"] or 0.0),
            final_assembly_cost=float(row["final_assembly_cost"] or 0.0),
            direct_cost_subtotal=float(row["direct_cost_subtotal"] or 0.0),
            grand_total_quote=float(row["grand_total_quote"] or 0.0),
            total_hours=float(row["total_hours"] or 0.0),
            reviewed_parts=int(row["reviewed_parts"] or 0),
            total_parts=int(row["total_parts"] or 0),
            notes=str(row["notes"] or ""),
            summary_json=str(row["summary_json"] or "{}"),
            created_at=str(row["created_at"]),
        )

    def save_project_state(
        self,
        result: ProjectAnalysisResult,
        reviews: Dict[str, PartReviewOverride],
        *,
        project_key: str,
        drawing_root_dir: Optional[Path] = None,
        bom_path: Optional[Path] = None,
        specs_dir: Optional[Path] = None,
        blueprints_dir: Optional[Path] = None,
        snapshot_label: Optional[str] = None,
        snapshot_notes: str = "",
    ) -> int:
        """Atomically upsert a project, sync all its part process records, and optionally append a quote snapshot."""
        key = str(project_key or "").strip()
        if not key:
            raise ValueError("project_key 不能为空")

        now_iso = _utc_now_iso()
        bom_str = str(bom_path) if bom_path is not None else str(result.bom_path or "")
        specs_str = str(specs_dir) if specs_dir is not None else str(result.specs_dir or "")
        bp_str = str(blueprints_dir) if blueprints_dir is not None else ""
        root_str = str(drawing_root_dir) if drawing_root_dir is not None else ""

        with self._connect() as conn:
            with conn:
                conn.execute(
                    """
                    INSERT INTO projects (
                        project_key, project_name, bom_path, specs_dir, blueprints_dir,
                        drawing_root_dir, preset_name, total_parts, reviewed_parts,
                        adjusted_parts, flagged_parts, self_made_cost, purchased_cost,
                        grand_total_quote, total_hours, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(project_key) DO UPDATE SET
                        project_name = excluded.project_name,
                        bom_path = excluded.bom_path,
                        specs_dir = excluded.specs_dir,
                        blueprints_dir = excluded.blueprints_dir,
                        drawing_root_dir = excluded.drawing_root_dir,
                        preset_name = excluded.preset_name,
                        total_parts = excluded.total_parts,
                        reviewed_parts = excluded.reviewed_parts,
                        adjusted_parts = excluded.adjusted_parts,
                        flagged_parts = excluded.flagged_parts,
                        self_made_cost = excluded.self_made_cost,
                        purchased_cost = excluded.purchased_cost,
                        grand_total_quote = excluded.grand_total_quote,
                        total_hours = excluded.total_hours,
                        updated_at = excluded.updated_at
                    """,
                    (
                        key,
                        result.project_name,
                        bom_str,
                        specs_str,
                        bp_str,
                        root_str,
                        result.rates.preset_name,
                        result.total_part_types,
                        result.reviewed_part_count,
                        result.adjusted_part_count,
                        result.flagged_part_count,
                        result.self_made_cost,
                        result.purchased_cost,
                        result.grand_total_quote,
                        result.total_hours,
                        now_iso,
                        now_iso,
                    ),
                )
                proj_row = conn.execute(
                    "SELECT id FROM projects WHERE project_key = ?",
                    (key,),
                ).fetchone()
                if proj_row is None:
                    raise RuntimeError(f"无法读取已保存项目的 ID: {key}")
                project_id = int(proj_row["id"])

                existing_dnos = {
                    str(r["drawing_no"])
                    for r in conn.execute(
                        "SELECT drawing_no FROM part_process_records WHERE project_id = ?",
                        (project_id,),
                    ).fetchall()
                }
                active_dnos = {p.drawing_no for p in result.parts}
                stale_dnos = existing_dnos - active_dnos
                if stale_dnos:
                    conn.executemany(
                        "DELETE FROM part_process_records WHERE project_id = ? AND drawing_no = ?",
                        [(project_id, dno) for dno in stale_dnos],
                    )

                upsert_rows: List[Tuple[Any, ...]] = []
                for part in result.parts:
                    steps_json = json.dumps(
                        [s.model_dump() for s in part.process_steps],
                        ensure_ascii=False,
                    )
                    ov = reviews.get(part.drawing_no)
                    ov_json = (
                        ov.model_dump_json()
                        if (ov is not None and not ov.is_empty_default())
                        else None
                    )
                    upsert_rows.append(
                        (
                            project_id,
                            part.drawing_no,
                            part.name,
                            part.module,
                            part.category,
                            part.material,
                            part.part_type,
                            part.qty,
                            part.effective_weight_kg,
                            part.blank_weight_kg,
                            part.material_unit_price,
                            part.heat_treatment,
                            part.surface_finish,
                            part.tolerances,
                            part.features_summary,
                            part.review_status,
                            part.reviewer_note,
                            steps_json,
                            ov_json,
                            part.total_process_hours,
                            part.material_cost,
                            part.machining_cost,
                            part.welding_cost,
                            part.heat_treat_cost,
                            part.surface_treat_cost,
                            part.extra_cost_rmb,
                            part.unit_cost,
                            part.batch_cost,
                            now_iso,
                        )
                    )

                if upsert_rows:
                    conn.executemany(
                        """
                        INSERT INTO part_process_records (
                            project_id, drawing_no, part_name, module, category, material,
                            part_type, qty, net_weight_kg, blank_weight_kg, material_unit_price,
                            heat_treatment, surface_finish, tolerances, features_summary,
                            review_status, reviewer_note, process_steps_json, override_json,
                            total_hours, material_cost, machining_cost, welding_cost,
                            heat_treat_cost, surface_treat_cost, extra_cost_rmb,
                            unit_cost, batch_cost, updated_at
                        ) VALUES (
                            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                        )
                        ON CONFLICT(project_id, drawing_no) DO UPDATE SET
                            part_name = excluded.part_name,
                            module = excluded.module,
                            category = excluded.category,
                            material = excluded.material,
                            part_type = excluded.part_type,
                            qty = excluded.qty,
                            net_weight_kg = excluded.net_weight_kg,
                            blank_weight_kg = excluded.blank_weight_kg,
                            material_unit_price = excluded.material_unit_price,
                            heat_treatment = excluded.heat_treatment,
                            surface_finish = excluded.surface_finish,
                            tolerances = excluded.tolerances,
                            features_summary = excluded.features_summary,
                            review_status = excluded.review_status,
                            reviewer_note = excluded.reviewer_note,
                            process_steps_json = excluded.process_steps_json,
                            override_json = excluded.override_json,
                            total_hours = excluded.total_hours,
                            material_cost = excluded.material_cost,
                            machining_cost = excluded.machining_cost,
                            welding_cost = excluded.welding_cost,
                            heat_treat_cost = excluded.heat_treat_cost,
                            surface_treat_cost = excluded.surface_treat_cost,
                            extra_cost_rmb = excluded.extra_cost_rmb,
                            unit_cost = excluded.unit_cost,
                            batch_cost = excluded.batch_cost,
                            updated_at = excluded.updated_at
                        """,
                        upsert_rows,
                    )

                clean_snap_label = str(snapshot_label or "").strip()
                if clean_snap_label:
                    conn.execute(
                        """
                        INSERT INTO quote_snapshots (
                            project_id, snapshot_label, preset_name, batch_sets,
                            self_made_cost, purchased_cost, final_assembly_cost,
                            direct_cost_subtotal, grand_total_quote, total_hours,
                            reviewed_parts, total_parts, notes, summary_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            project_id,
                            clean_snap_label,
                            result.rates.preset_name,
                            result.rates.batch_sets,
                            result.self_made_cost,
                            result.purchased_cost,
                            result.final_assembly_cost,
                            result.direct_cost_subtotal,
                            result.grand_total_quote,
                            result.total_hours,
                            result.reviewed_part_count,
                            result.total_part_types,
                            str(snapshot_notes or "").strip(),
                            _build_snapshot_summary(result),
                            now_iso,
                        ),
                    )
        return project_id

    def load_project_reviews(
        self, project_key: str
    ) -> Tuple[Dict[str, PartReviewOverride], Optional[str]]:
        """Load all non-empty PartReviewOverride records for project_key along with project updated_at ISO."""
        key = str(project_key or "").strip()
        if not key:
            return {}, None
        with self._connect() as conn:
            proj = conn.execute(
                "SELECT id, updated_at FROM projects WHERE project_key = ?",
                (key,),
            ).fetchone()
            if proj is None:
                return {}, None
            rows = conn.execute(
                """
                SELECT drawing_no, override_json
                FROM part_process_records
                WHERE project_id = ? AND override_json IS NOT NULL
                """,
                (int(proj["id"]),),
            ).fetchall()

        reviews: Dict[str, PartReviewOverride] = {}
        for r in rows:
            dno = str(r["drawing_no"])
            ov = _parse_validated_override(
                r["override_json"],
                context=f"数据库零件 {dno}",
            )
            if ov is not None and not ov.is_empty_default():
                reviews[dno] = ov
        return reviews, str(proj["updated_at"])

    def get_project_by_key(self, project_key: str) -> Optional[ProjectRecord]:
        key = str(project_key or "").strip()
        if not key:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM projects WHERE project_key = ?",
                (key,),
            ).fetchone()
        return self._row_to_project(row) if row is not None else None

    def list_projects(self, search: str = "") -> List[ProjectRecord]:
        kw = str(search or "").strip()
        with self._connect() as conn:
            if kw:
                pattern = f"%{_escape_like(kw)}%"
                rows = conn.execute(
                    """
                    SELECT * FROM projects
                    WHERE project_name LIKE ? ESCAPE '\\'
                       OR bom_path LIKE ? ESCAPE '\\'
                       OR drawing_root_dir LIKE ? ESCAPE '\\'
                       OR preset_name LIKE ? ESCAPE '\\'
                    ORDER BY updated_at DESC, id DESC
                    """,
                    (pattern, pattern, pattern, pattern),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM projects ORDER BY updated_at DESC, id DESC"
                ).fetchall()
        return [self._row_to_project(r) for r in rows]

    def delete_project(self, project_id: int) -> bool:
        with self._connect() as conn:
            with conn:
                cur = conn.execute("DELETE FROM projects WHERE id = ?", (int(project_id),))
                return cur.rowcount > 0

    def create_snapshot(
        self,
        project_id: int,
        result: ProjectAnalysisResult,
        label: str,
        notes: str = "",
    ) -> int:
        clean_label = str(label or "").strip()
        if not clean_label:
            raise ValueError("报价快照名称不能为空")
        now_iso = _utc_now_iso()
        with self._connect() as conn:
            with conn:
                cur = conn.execute(
                    """
                    INSERT INTO quote_snapshots (
                        project_id, snapshot_label, preset_name, batch_sets,
                        self_made_cost, purchased_cost, final_assembly_cost,
                        direct_cost_subtotal, grand_total_quote, total_hours,
                        reviewed_parts, total_parts, notes, summary_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(project_id),
                        clean_label,
                        result.rates.preset_name,
                        result.rates.batch_sets,
                        result.self_made_cost,
                        result.purchased_cost,
                        result.final_assembly_cost,
                        result.direct_cost_subtotal,
                        result.grand_total_quote,
                        result.total_hours,
                        result.reviewed_part_count,
                        result.total_part_types,
                        str(notes or "").strip(),
                        _build_snapshot_summary(result),
                        now_iso,
                    ),
                )
                return int(cur.lastrowid)

    def list_snapshots(self, project_id: int) -> List[QuoteSnapshotRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM quote_snapshots
                WHERE project_id = ?
                ORDER BY created_at DESC, id DESC
                """,
                (int(project_id),),
            ).fetchall()
        return [self._row_to_snapshot(r) for r in rows]

    # ------------------------------------------------------------------
    # Cross-Project Historical Process Similarity Search
    # ------------------------------------------------------------------
    def search_similar_parts(
        self,
        query: str = "",
        *,
        material: str = "",
        category: str = "",
        target_weight_kg: Optional[float] = None,
        reviewed_only: bool = False,
        exclude_project_key: Optional[str] = None,
        limit: int = 50,
    ) -> List[HistoricalPartMatch]:
        """Search historical part records across projects with deterministic relevance scoring."""
        clauses: List[str] = []
        params: List[Any] = []

        if exclude_project_key:
            clauses.append("p.project_key != ?")
            params.append(str(exclude_project_key).strip())
        if reviewed_only:
            clauses.append("r.review_status IN (?, ?)")
            params.extend(["已复审", "已调整"])
        clean_cat = str(category or "").strip()
        if clean_cat:
            clauses.append("LOWER(COALESCE(r.category, '')) = LOWER(?)")
            params.append(clean_cat)
        clean_mat = str(material or "").strip()
        if clean_mat:
            clauses.append("LOWER(COALESCE(r.material, '')) LIKE LOWER(?) ESCAPE '\\'")
            params.append(f"%{_escape_like(clean_mat)}%")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT
                p.project_name AS source_project_name,
                p.project_key AS source_project_key,
                r.drawing_no,
                r.part_name,
                r.material,
                r.category,
                r.net_weight_kg,
                r.heat_treatment,
                r.surface_finish,
                r.features_summary,
                r.review_status,
                r.reviewer_note,
                r.process_steps_json,
                r.override_json,
                r.total_hours,
                r.unit_cost,
                r.batch_cost,
                r.updated_at
            FROM part_process_records AS r
            INNER JOIN projects AS p ON p.id = r.project_id
            {where_sql}
        """

        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()

        q_clean = str(query or "").strip().lower()
        q_tokens = [tok for tok in q_clean.split() if tok]
        mat_lower = clean_mat.lower()

        matches: List[HistoricalPartMatch] = []
        for r in rows:
            dno = str(r["drawing_no"] or "")
            dno_l = dno.lower()
            pname = str(r["part_name"] or "")
            pname_l = pname.lower()
            rmat = str(r["material"] or "")
            rmat_l = rmat.lower()
            rcat = str(r["category"] or "")
            rfeat = str(r["features_summary"] or "")
            rnote = str(r["reviewer_note"] or "")
            rproj = str(r["source_project_name"] or "")
            rstatus = str(r["review_status"] or "待复审")
            rwt = float(r["net_weight_kg"] or 0.0)

            haystack = f"{dno_l} {pname_l} {rmat_l} {rcat.lower()} {rfeat.lower()} {rnote.lower()} {rproj.lower()}"
            if q_tokens and not any(tok in haystack for tok in q_tokens):
                continue

            # Deterministic priority hierarchy:
            # exact drawing_no (+1000) > reviewed/adjusted (+320/+300) > material (+90) + close weight (+60) > name/keyword (+80)
            score = 0.0
            if q_clean:
                if dno_l == q_clean:
                    score += 1000.0
                elif q_clean in dno_l:
                    score += 120.0

            if rstatus == "已复审":
                score += 320.0
            elif rstatus == "已调整":
                score += 300.0
            elif rstatus == "存疑待核":
                score -= 20.0

            if mat_lower:
                if rmat_l == mat_lower:
                    score += 90.0
                elif mat_lower in rmat_l:
                    score += 55.0
            elif q_clean:
                if rmat_l and rmat_l == q_clean:
                    score += 60.0
                elif rmat_l and any(tok == rmat_l or tok in rmat_l for tok in q_tokens):
                    score += 35.0

            if target_weight_kg is not None and target_weight_kg > 0.0 and rwt > 0.0:
                rel_diff = abs(rwt - target_weight_kg) / max(target_weight_kg, rwt)
                score += round(60.0 * max(0.0, 1.0 - rel_diff), 2)

            if q_clean:
                if pname_l == q_clean:
                    score += 80.0
                elif q_clean in pname_l:
                    score += 50.0
                token_hits = sum(1 for tok in q_tokens if tok in f"{pname_l} {rfeat.lower()} {rnote.lower()}")
                score += min(45.0, token_hits * 15.0)

            steps = _parse_validated_steps(
                str(r["process_steps_json"] or "[]"),
                context=f"历史零件 {dno}",
            )
            ov = _parse_validated_override(
                r["override_json"],
                context=f"历史零件 {dno}",
            )
            route_sum = _format_ascii_route_summary(
                steps,
                heat_treatment=str(r["heat_treatment"] or ""),
                surface_finish=str(r["surface_finish"] or ""),
            )

            matches.append(
                HistoricalPartMatch(
                    source_project_name=rproj,
                    source_project_key=str(r["source_project_key"] or ""),
                    drawing_no=dno,
                    part_name=pname,
                    material=rmat,
                    category=rcat,
                    net_weight_kg=rwt,
                    review_status=rstatus,
                    reviewer_note=rnote,
                    route_summary=route_sum,
                    total_hours=float(r["total_hours"] or 0.0),
                    unit_cost=float(r["unit_cost"] or 0.0),
                    batch_cost=float(r["batch_cost"] or 0.0),
                    process_steps=steps,
                    override=ov,
                    updated_at=str(r["updated_at"] or ""),
                    match_score=round(score, 1),
                )
            )

        matches.sort(
            key=lambda m: (-m.match_score, -(parse_iso_timestamp(m.updated_at).timestamp() if parse_iso_timestamp(m.updated_at) else 0.0), m.drawing_no)
        )
        return matches[: max(1, int(limit))]

    # ------------------------------------------------------------------
    # Database Export & Import (.db/.sqlite online backup & .json bundle)
    # ------------------------------------------------------------------
    def export_database(self, target_path: Path | str) -> Path:
        """Atomically export the database as a consistent SQLite backup (.db/.sqlite) or structured .json bundle."""
        target = _validate_local_file_path(
            target_path,
            allowed_exts=_IMPORT_EXPORT_EXTS,
            must_exist=False,
        )
        try:
            if target.resolve() == self.db_path.resolve():
                raise ValueError("不能将数据库导出覆盖到当前正在使用的数据库自身")
        except OSError:
            pass

        ext = target.suffix.lower()
        target.parent.mkdir(parents=True, exist_ok=True)

        if ext in _DB_FILE_EXTS:
            tmp_path: Optional[Path] = None
            src_conn: Optional[sqlite3.Connection] = None
            dst_conn: Optional[sqlite3.Connection] = None
            try:
                fd, raw_tmp = tempfile.mkstemp(
                    prefix=f".{target.stem}_",
                    suffix=".tmp",
                    dir=str(target.parent),
                )
                os.close(fd)
                tmp_path = Path(raw_tmp)

                src_conn = sqlite3.connect(str(self.db_path), timeout=10.0)
                dst_conn = sqlite3.connect(str(tmp_path), timeout=10.0)
                src_conn.backup(dst_conn)
                dst_conn.execute("PRAGMA journal_mode=DELETE;")
                dst_conn.commit()

                dst_conn.close()
                dst_conn = None
                src_conn.close()
                src_conn = None

                os.replace(tmp_path, target)
                tmp_path = None
                for sidecar in (
                    target.with_name(target.name + "-wal"),
                    target.with_name(target.name + "-shm"),
                ):
                    if sidecar.is_file():
                        try:
                            sidecar.unlink()
                        except OSError:
                            pass
                return target
            finally:
                if dst_conn is not None:
                    dst_conn.close()
                if src_conn is not None:
                    src_conn.close()
                if tmp_path is not None and tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass

        # JSON bundle export
        with self._connect() as conn:
            proj_rows = conn.execute("SELECT * FROM projects ORDER BY id ASC").fetchall()
            id_to_key = {int(r["id"]): str(r["project_key"]) for r in proj_rows}
            projects_data = [dict(r) for r in proj_rows]

            part_rows = conn.execute(
                "SELECT * FROM part_process_records ORDER BY project_id ASC, drawing_no ASC"
            ).fetchall()
            parts_data: List[Dict[str, Any]] = []
            for r in part_rows:
                item = dict(r)
                item["project_key"] = id_to_key.get(int(r["project_id"]), "")
                parts_data.append(item)

            snap_rows = conn.execute(
                "SELECT * FROM quote_snapshots ORDER BY project_id ASC, created_at ASC, id ASC"
            ).fetchall()
            snaps_data: List[Dict[str, Any]] = []
            for r in snap_rows:
                item = dict(r)
                item["project_key"] = id_to_key.get(int(r["project_id"]), "")
                snaps_data.append(item)

            preset_rows = conn.execute(
                "SELECT key, payload_json, updated_at FROM db_presets ORDER BY key ASC"
            ).fetchall()
            presets_data = [dict(r) for r in preset_rows]

        bundle = {
            "bundle_format": "mfg_quote_database",
            "schema_version": "2.5",
            "exported_at": _utc_now_iso(),
            "db_presets": presets_data,
            "projects": projects_data,
            "part_process_records": parts_data,
            "quote_snapshots": snaps_data,
        }
        return _atomic_write_json(target, bundle)

    def _read_import_payload_from_sqlite(
        self, source: Path
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
        self._verify_sqlite_file_header(source)
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(str(source), timeout=10.0)
            conn.row_factory = sqlite3.Row
            tables = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            missing = _REQUIRED_TABLES - tables
            if missing:
                raise ValueError(
                    f"导入数据库缺少必要数据表 ({source.name}): {', '.join(sorted(missing))}"
                )

            proj_rows = conn.execute("SELECT * FROM projects").fetchall()
            id_to_key = {int(r["id"]): str(r["project_key"]) for r in proj_rows}
            projects = [dict(r) for r in proj_rows]

            parts: List[Dict[str, Any]] = []
            for r in conn.execute("SELECT * FROM part_process_records").fetchall():
                item = dict(r)
                item["project_key"] = id_to_key.get(int(r["project_id"]), "")
                parts.append(item)

            snaps: List[Dict[str, Any]] = []
            for r in conn.execute("SELECT * FROM quote_snapshots").fetchall():
                item = dict(r)
                item["project_key"] = id_to_key.get(int(r["project_id"]), "")
                snaps.append(item)

            presets: List[Dict[str, Any]] = []
            if "db_presets" in tables:
                presets = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT key, payload_json, updated_at FROM db_presets"
                    ).fetchall()
                ]
            return projects, parts, snaps, presets
        except sqlite3.DatabaseError as exc:
            raise ValueError(f"读取待导入 SQLite 数据库失败 ({source.name}): {exc}") from exc
        finally:
            if conn is not None:
                conn.close()

    def _read_import_payload_from_json(
        self, source: Path
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
        try:
            raw = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"读取数据库 JSON 备份失败 ({source.name}): {exc}") from exc
        if not isinstance(raw, dict):
            raise ValueError(f"数据库 JSON 备份顶层必须为对象 ({source.name})")
        fmt = raw.get("bundle_format")
        if fmt is not None and fmt != "mfg_quote_database":
            raise ValueError(f"数据库 JSON 备份格式标识无效 ({source.name}): {fmt!r}")
        if str(raw.get("schema_version") or "") != "2.5":
            raise ValueError(f"数据库 JSON 备份版本不受支持 ({source.name}): {raw.get('schema_version')!r}")

        for key in ("projects", "part_process_records", "quote_snapshots"):
            if not isinstance(raw.get(key), list):
                raise ValueError(f"数据库 JSON 备份缺少有效列表字段 {key!r} ({source.name})")
        raw_presets = raw.get("db_presets", [])
        if not isinstance(raw_presets, list):
            raise ValueError(f"数据库 JSON 备份字段 'db_presets' 必须为列表 ({source.name})")

        projects = [p for p in raw["projects"] if isinstance(p, dict)]
        parts = [p for p in raw["part_process_records"] if isinstance(p, dict)]
        snaps = [s for s in raw["quote_snapshots"] if isinstance(s, dict)]
        presets = [pr for pr in raw_presets if isinstance(pr, dict)]
        if (
            len(projects) != len(raw["projects"])
            or len(parts) != len(raw["part_process_records"])
            or len(snaps) != len(raw["quote_snapshots"])
            or len(presets) != len(raw_presets)
        ):
            raise ValueError(f"数据库 JSON 备份包含非对象条目 ({source.name})")

        # Map legacy project_id -> project_key if project_key omitted on child rows
        id_to_key = {
            p.get("id"): str(p.get("project_key") or "")
            for p in projects
            if p.get("id") is not None
        }
        for rec in parts:
            if not rec.get("project_key") and rec.get("project_id") in id_to_key:
                rec["project_key"] = id_to_key[rec["project_id"]]
        for rec in snaps:
            if not rec.get("project_key") and rec.get("project_id") in id_to_key:
                rec["project_key"] = id_to_key[rec["project_id"]]
        return projects, parts, snaps, presets

    @staticmethod
    def _validate_import_records(
        projects: List[Dict[str, Any]],
        parts: List[Dict[str, Any]],
        snaps: List[Dict[str, Any]],
        presets: List[Dict[str, Any]],
    ) -> None:
        valid_keys: set[str] = set()
        for idx, proj in enumerate(projects, start=1):
            pkey = str(proj.get("project_key") or "").strip()
            pname = str(proj.get("project_name") or "").strip()
            if not pkey or not pname:
                raise ValueError(f"待导入项目第 {idx} 条缺少 project_key 或 project_name")
            valid_keys.add(pkey)

        for idx, part in enumerate(parts, start=1):
            pkey = str(part.get("project_key") or "").strip()
            dno = str(part.get("drawing_no") or "").strip()
            if not pkey or pkey not in valid_keys or not dno:
                raise ValueError(f"待导入零件记录第 {idx} 条缺少有效 project_key 或 drawing_no")
            _parse_validated_steps(
                str(part.get("process_steps_json") or ""),
                context=f"待导入零件 {dno}",
            )
            _parse_validated_override(
                part.get("override_json"),
                context=f"待导入零件 {dno}",
            )

        for idx, snap in enumerate(snaps, start=1):
            pkey = str(snap.get("project_key") or "").strip()
            lbl = str(snap.get("snapshot_label") or "").strip()
            if not pkey or pkey not in valid_keys or not lbl:
                raise ValueError(f"待导入报价快照第 {idx} 条缺少有效 project_key 或 snapshot_label")
            try:
                json.loads(str(snap.get("summary_json") or "{}"))
            except json.JSONDecodeError as exc:
                raise ValueError(f"待导入报价快照第 {idx} 条 summary_json 损坏: {exc}") from exc

        for idx, pr in enumerate(presets, start=1):
            k = str(pr.get("key") or "").strip()
            payload = str(pr.get("payload_json") or "")
            if not k or not payload:
                raise ValueError(f"待导入基础参数快照第 {idx} 条缺少 key 或 payload_json")
            if k == "shop_rates":
                try:
                    ShopRatesConfig.model_validate_json(payload)
                except (ValidationError, ValueError) as exc:
                    raise ValueError(f"待导入设备与基础参数快照校验失败: {exc}") from exc

    def import_database(self, source_path: Path | str, *, merge: bool = True) -> Dict[str, int]:
        """Validate and atomically import/merge a .db/.sqlite or v2.5 .json database backup."""
        source = _validate_local_file_path(
            source_path,
            allowed_exts=_IMPORT_EXPORT_EXTS,
            must_exist=True,
        )
        try:
            if source.resolve() == self.db_path.resolve():
                raise ValueError("不能将当前数据库导入到自身")
        except OSError:
            pass

        if source.suffix.lower() in _DB_FILE_EXTS:
            projects, parts, snaps, presets = self._read_import_payload_from_sqlite(source)
        else:
            projects, parts, snaps, presets = self._read_import_payload_from_json(source)

        self._validate_import_records(projects, parts, snaps, presets)

        counts = {
            "projects_added": 0,
            "projects_updated": 0,
            "parts_imported": 0,
            "snapshots_imported": 0,
            "presets_imported": 0,
        }
        now_iso = _utc_now_iso()

        with self._connect() as conn:
            with conn:
                if not merge:
                    conn.execute("DELETE FROM quote_snapshots")
                    conn.execute("DELETE FROM part_process_records")
                    conn.execute("DELETE FROM projects")
                    conn.execute("DELETE FROM db_presets")

                key_to_id: Dict[str, int] = {}
                for proj in projects:
                    pkey = str(proj["project_key"]).strip()
                    inc_updated = str(proj.get("updated_at") or now_iso)
                    inc_created = str(proj.get("created_at") or inc_updated)

                    existing = conn.execute(
                        "SELECT id, updated_at FROM projects WHERE project_key = ?",
                        (pkey,),
                    ).fetchone()
                    if existing is None:
                        cur = conn.execute(
                            """
                            INSERT INTO projects (
                                project_key, project_name, bom_path, specs_dir, blueprints_dir,
                                drawing_root_dir, preset_name, total_parts, reviewed_parts,
                                adjusted_parts, flagged_parts, self_made_cost, purchased_cost,
                                grand_total_quote, total_hours, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                pkey,
                                str(proj.get("project_name") or ""),
                                str(proj.get("bom_path") or ""),
                                str(proj.get("specs_dir") or ""),
                                str(proj.get("blueprints_dir") or ""),
                                str(proj.get("drawing_root_dir") or ""),
                                str(proj.get("preset_name") or ""),
                                int(proj.get("total_parts") or 0),
                                int(proj.get("reviewed_parts") or 0),
                                int(proj.get("adjusted_parts") or 0),
                                int(proj.get("flagged_parts") or 0),
                                float(proj.get("self_made_cost") or 0.0),
                                float(proj.get("purchased_cost") or 0.0),
                                float(proj.get("grand_total_quote") or 0.0),
                                float(proj.get("total_hours") or 0.0),
                                inc_created,
                                inc_updated,
                            ),
                        )
                        key_to_id[pkey] = int(cur.lastrowid)
                        counts["projects_added"] += 1
                    else:
                        pid = int(existing["id"])
                        key_to_id[pkey] = pid
                        if _is_newer_iso(inc_updated, str(existing["updated_at"] or "")):
                            conn.execute(
                                """
                                UPDATE projects SET
                                    project_name = ?, bom_path = ?, specs_dir = ?, blueprints_dir = ?,
                                    drawing_root_dir = ?, preset_name = ?, total_parts = ?, reviewed_parts = ?,
                                    adjusted_parts = ?, flagged_parts = ?, self_made_cost = ?, purchased_cost = ?,
                                    grand_total_quote = ?, total_hours = ?, updated_at = ?
                                WHERE id = ?
                                """,
                                (
                                    str(proj.get("project_name") or ""),
                                    str(proj.get("bom_path") or ""),
                                    str(proj.get("specs_dir") or ""),
                                    str(proj.get("blueprints_dir") or ""),
                                    str(proj.get("drawing_root_dir") or ""),
                                    str(proj.get("preset_name") or ""),
                                    int(proj.get("total_parts") or 0),
                                    int(proj.get("reviewed_parts") or 0),
                                    int(proj.get("adjusted_parts") or 0),
                                    int(proj.get("flagged_parts") or 0),
                                    float(proj.get("self_made_cost") or 0.0),
                                    float(proj.get("purchased_cost") or 0.0),
                                    float(proj.get("grand_total_quote") or 0.0),
                                    float(proj.get("total_hours") or 0.0),
                                    inc_updated,
                                    pid,
                                ),
                            )
                            counts["projects_updated"] += 1

                for part in parts:
                    pkey = str(part["project_key"]).strip()
                    pid = key_to_id[pkey]
                    dno = str(part["drawing_no"]).strip()
                    inc_updated = str(part.get("updated_at") or now_iso)
                    existing_part = conn.execute(
                        "SELECT updated_at FROM part_process_records WHERE project_id = ? AND drawing_no = ?",
                        (pid, dno),
                    ).fetchone()
                    if existing_part is not None and not _is_newer_iso(
                        inc_updated, str(existing_part["updated_at"] or "")
                    ):
                        continue

                    conn.execute(
                        """
                        INSERT INTO part_process_records (
                            project_id, drawing_no, part_name, module, category, material,
                            part_type, qty, net_weight_kg, blank_weight_kg, material_unit_price,
                            heat_treatment, surface_finish, tolerances, features_summary,
                            review_status, reviewer_note, process_steps_json, override_json,
                            total_hours, material_cost, machining_cost, welding_cost,
                            heat_treat_cost, surface_treat_cost, extra_cost_rmb,
                            unit_cost, batch_cost, updated_at
                        ) VALUES (
                            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                        )
                        ON CONFLICT(project_id, drawing_no) DO UPDATE SET
                            part_name = excluded.part_name,
                            module = excluded.module,
                            category = excluded.category,
                            material = excluded.material,
                            part_type = excluded.part_type,
                            qty = excluded.qty,
                            net_weight_kg = excluded.net_weight_kg,
                            blank_weight_kg = excluded.blank_weight_kg,
                            material_unit_price = excluded.material_unit_price,
                            heat_treatment = excluded.heat_treatment,
                            surface_finish = excluded.surface_finish,
                            tolerances = excluded.tolerances,
                            features_summary = excluded.features_summary,
                            review_status = excluded.review_status,
                            reviewer_note = excluded.reviewer_note,
                            process_steps_json = excluded.process_steps_json,
                            override_json = excluded.override_json,
                            total_hours = excluded.total_hours,
                            material_cost = excluded.material_cost,
                            machining_cost = excluded.machining_cost,
                            welding_cost = excluded.welding_cost,
                            heat_treat_cost = excluded.heat_treat_cost,
                            surface_treat_cost = excluded.surface_treat_cost,
                            extra_cost_rmb = excluded.extra_cost_rmb,
                            unit_cost = excluded.unit_cost,
                            batch_cost = excluded.batch_cost,
                            updated_at = excluded.updated_at
                        """,
                        (
                            pid,
                            dno,
                            str(part.get("part_name") or ""),
                            str(part.get("module") or ""),
                            str(part.get("category") or ""),
                            str(part.get("material") or ""),
                            str(part.get("part_type") or ""),
                            int(part.get("qty") or 1),
                            float(part.get("net_weight_kg") or 0.0),
                            float(part.get("blank_weight_kg") or 0.0),
                            float(part.get("material_unit_price") or 0.0),
                            str(part.get("heat_treatment") or ""),
                            str(part.get("surface_finish") or ""),
                            str(part.get("tolerances") or ""),
                            str(part.get("features_summary") or ""),
                            str(part.get("review_status") or "待复审"),
                            str(part.get("reviewer_note") or ""),
                            str(part.get("process_steps_json") or "[]"),
                            part.get("override_json"),
                            float(part.get("total_hours") or 0.0),
                            float(part.get("material_cost") or 0.0),
                            float(part.get("machining_cost") or 0.0),
                            float(part.get("welding_cost") or 0.0),
                            float(part.get("heat_treat_cost") or 0.0),
                            float(part.get("surface_treat_cost") or 0.0),
                            float(part.get("extra_cost_rmb") or 0.0),
                            float(part.get("unit_cost") or 0.0),
                            float(part.get("batch_cost") or 0.0),
                            inc_updated,
                        ),
                    )
                    counts["parts_imported"] += 1

                for snap in snaps:
                    pkey = str(snap["project_key"]).strip()
                    pid = key_to_id[pkey]
                    lbl = str(snap["snapshot_label"]).strip()
                    created = str(snap.get("created_at") or now_iso)
                    dup = conn.execute(
                        """
                        SELECT 1 FROM quote_snapshots
                        WHERE project_id = ? AND snapshot_label = ? AND created_at = ?
                        LIMIT 1
                        """,
                        (pid, lbl, created),
                    ).fetchone()
                    if dup is not None:
                        continue
                    conn.execute(
                        """
                        INSERT INTO quote_snapshots (
                            project_id, snapshot_label, preset_name, batch_sets,
                            self_made_cost, purchased_cost, final_assembly_cost,
                            direct_cost_subtotal, grand_total_quote, total_hours,
                            reviewed_parts, total_parts, notes, summary_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            pid,
                            lbl,
                            str(snap.get("preset_name") or ""),
                            int(snap.get("batch_sets") or 1),
                            float(snap.get("self_made_cost") or 0.0),
                            float(snap.get("purchased_cost") or 0.0),
                            float(snap.get("final_assembly_cost") or 0.0),
                            float(snap.get("direct_cost_subtotal") or 0.0),
                            float(snap.get("grand_total_quote") or 0.0),
                            float(snap.get("total_hours") or 0.0),
                            int(snap.get("reviewed_parts") or 0),
                            int(snap.get("total_parts") or 0),
                            str(snap.get("notes") or ""),
                            str(snap.get("summary_json") or "{}"),
                            created,
                        ),
                    )
                    counts["snapshots_imported"] += 1

                for pr in presets:
                    pr_key = str(pr["key"]).strip()
                    pr_payload = str(pr["payload_json"])
                    pr_updated = str(pr.get("updated_at") or now_iso)
                    existing_pr = conn.execute(
                        "SELECT updated_at FROM db_presets WHERE key = ?",
                        (pr_key,),
                    ).fetchone()
                    if existing_pr is not None and not _is_newer_iso(
                        pr_updated, str(existing_pr["updated_at"] or "")
                    ):
                        continue
                    conn.execute(
                        """
                        INSERT INTO db_presets (key, payload_json, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET
                            payload_json = excluded.payload_json,
                            updated_at = excluded.updated_at
                        """,
                        (pr_key, pr_payload, pr_updated),
                    )
                    counts["presets_imported"] += 1

        return counts


def create_new_database(target_path: Path | str) -> ProcessDatabase:
    """Module-level helper creating a brand-new SQLite equipment-and-parts database."""
    return ProcessDatabase.create_new_database(target_path)
