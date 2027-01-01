"""Drawing-folder companion process document sync, manifest persistence, and one-click folder discovery."""

from __future__ import annotations

import datetime as _dt
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Dict, Optional, Tuple

from pydantic import ValidationError

from mfg_quote.ingestor import load_part_reviews, save_part_reviews
from mfg_quote.models import PartReviewOverride, ProjectAnalysisResult

COMPANION_DOCS_DIRNAME = "_工艺文档"
MANIFEST_FILENAME = "project_manifest.json"
REVIEWS_FILENAME = "part_reviews.json"
CARDS_SUBDIRNAME = "工艺过程卡"
HTML_SUMMARY_FILENAME = "全部零件工艺过程卡汇总.html"

_BOM_SUBFOLDER_NAMES = frozenset({"A0", "A1", "A2", "A3", "A4", "BOM", "EXCEL", "XLSX"})


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="microseconds")


def _is_safe_local_path(path: Optional[Path | str]) -> bool:
    if path is None:
        return False
    raw = str(path).strip()
    if not raw or "\x00" in raw:
        return False
    if raw.startswith(("\\\\", "//", "\\/", "/\\")):
        return False
    p = Path(raw)
    if p.drive.startswith(("\\\\", "//")):
        return False
    return True


def _atomic_write_text(target: Path, content: str) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    try:
        fd, raw_tmp = tempfile.mkstemp(
            prefix=f".{target.stem}_",
            suffix=".tmp",
            dir=str(target.parent),
        )
        tmp_path = Path(raw_tmp)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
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


def _atomic_save_reviews(target: Path, reviews: Dict[str, PartReviewOverride]) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    try:
        fd, raw_tmp = tempfile.mkstemp(
            prefix=".part_reviews_",
            suffix=".tmp",
            dir=str(target.parent),
        )
        os.close(fd)
        tmp_path = Path(raw_tmp)
        save_part_reviews(tmp_path, reviews)
        os.replace(tmp_path, target)
        tmp_path = None
        return target
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def resolve_drawing_root_dir(
    bom_path: Optional[Path],
    specs_dir: Optional[Path] = None,
    blueprints_dir: Optional[Path] = None,
) -> Optional[Path]:
    """Resolve the drawing project root folder where companion `_工艺文档` belongs."""
    if bom_path is not None:
        if not _is_safe_local_path(bom_path):
            return None
        bp = Path(bom_path)
        parent = bp.parent
        if not _is_safe_local_path(parent):
            return None
        if (
            parent.name.upper() in _BOM_SUBFOLDER_NAMES
            and parent.parent != parent
            and parent.parent.exists()
        ):
            return parent.parent
        return parent

    if specs_dir is not None:
        if not _is_safe_local_path(specs_dir):
            return None
        sp = Path(specs_dir)
        if sp.name.startswith(("00_", "_")) and sp.parent != sp and sp.parent.exists():
            return sp.parent
        return sp

    if blueprints_dir is not None:
        if not _is_safe_local_path(blueprints_dir):
            return None
        bdir = Path(blueprints_dir)
        if bdir.name.startswith(("00_", "_")) and bdir.parent != bdir and bdir.parent.exists():
            return bdir.parent
        return bdir

    return None


def companion_docs_dir(drawing_root_dir: Path) -> Path:
    """Return `<drawing_root_dir>/_工艺文档` after validating local path safety."""
    if not _is_safe_local_path(drawing_root_dir):
        raise ValueError(f"无效或不安全的图纸根目录路径: {drawing_root_dir!r}")
    return Path(drawing_root_dir) / COMPANION_DOCS_DIRNAME


def _compute_relpath(target: Optional[Path], root: Path) -> str:
    if target is None or not _is_safe_local_path(target):
        return ""
    try:
        rel = Path(target).resolve().relative_to(root.resolve())
        return rel.as_posix()
    except (OSError, ValueError):
        return ""


def sync_companion_docs(
    drawing_root_dir: Path,
    result: ProjectAnalysisResult,
    reviews: Dict[str, PartReviewOverride],
    *,
    bom_path: Optional[Path] = None,
    specs_dir: Optional[Path] = None,
    blueprints_dir: Optional[Path] = None,
    include_html_summary: bool = True,
) -> Dict[str, Path]:
    """Atomically write project_manifest.json, part_reviews.json, and process cards into `<drawing_root>/_工艺文档`."""
    docs_dir = companion_docs_dir(drawing_root_dir)
    cards_dir = docs_dir / CARDS_SUBDIRNAME
    docs_dir.mkdir(parents=True, exist_ok=True)
    cards_dir.mkdir(parents=True, exist_ok=True)

    root_p = Path(drawing_root_dir)
    eff_bom = bom_path if bom_path is not None else (Path(result.bom_path) if result.bom_path else None)
    eff_specs = specs_dir if specs_dir is not None else (Path(result.specs_dir) if result.specs_dir else None)

    updated_at = _utc_now_iso()
    manifest: Dict[str, Any] = {
        "schema_version": "2.5",
        "project_name": result.project_name,
        "bom_path": str(eff_bom) if eff_bom is not None else "",
        "bom_relpath": _compute_relpath(eff_bom, root_p),
        "specs_dir": str(eff_specs) if eff_specs is not None else "",
        "specs_relpath": _compute_relpath(eff_specs, root_p),
        "blueprints_dir": str(blueprints_dir) if blueprints_dir is not None else "",
        "blueprints_relpath": _compute_relpath(blueprints_dir, root_p),
        "preset_name": result.rates.preset_name,
        "total_parts": result.total_part_types,
        "reviewed_parts": result.reviewed_part_count,
        "adjusted_parts": result.adjusted_part_count,
        "flagged_parts": result.flagged_part_count,
        "self_made_cost": result.self_made_cost,
        "purchased_cost": result.purchased_cost,
        "grand_total_quote": result.grand_total_quote,
        "total_hours": result.total_hours,
        "updated_at": updated_at,
    }

    reviews_path = _atomic_save_reviews(docs_dir / REVIEWS_FILENAME, reviews)
    manifest_path = _atomic_write_text(
        docs_dir / MANIFEST_FILENAME,
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
    )

    from mfg_quote.exporters import (
        _sanitize_filename,
        render_part_markdown,
        render_process_cards_html,
    )

    batch_sets = result.rates.batch_sets
    written_card_names: set[str] = set()
    for part in result.parts:
        fname = f"{_sanitize_filename(part.safe_id)}_{_sanitize_filename(part.name)}_工艺过程卡.md"
        written_card_names.add(fname)
        _atomic_write_text(cards_dir / fname, render_part_markdown(part, batch_sets))

    # Remove stale process card markdowns for parts no longer in BOM
    for existing_md in cards_dir.glob("*_工艺过程卡.md"):
        if existing_md.name not in written_card_names:
            try:
                existing_md.unlink()
            except OSError:
                pass

    outputs: Dict[str, Path] = {
        "docs_dir": docs_dir,
        "manifest": manifest_path,
        "reviews": reviews_path,
        "cards_dir": cards_dir,
    }
    if include_html_summary:
        html_path = _atomic_write_text(
            cards_dir / HTML_SUMMARY_FILENAME,
            render_process_cards_html(result),
        )
        outputs["html_summary"] = html_path

    return outputs


def load_companion_docs(
    drawing_root_dir: Optional[Path],
) -> Tuple[Optional[dict], Dict[str, PartReviewOverride], Optional[str]]:
    """Read `<drawing_root_dir>/_工艺文档` manifest and portable reviews safely; raise ValueError on corrupt JSON."""
    if drawing_root_dir is None or not _is_safe_local_path(drawing_root_dir):
        return None, {}, None
    docs_dir = Path(drawing_root_dir) / COMPANION_DOCS_DIRNAME
    if not docs_dir.is_dir():
        return None, {}, None

    manifest: Optional[dict] = None
    manifest_path = docs_dir / MANIFEST_FILENAME
    if manifest_path.is_file():
        try:
            raw_m = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"读取图纸目录项目清单失败 ({manifest_path}): {exc}") from exc
        if not isinstance(raw_m, dict):
            raise ValueError(f"图纸目录项目清单格式无效 ({manifest_path}): 顶层必须为 JSON 对象")
        manifest = raw_m

    reviews: Dict[str, PartReviewOverride] = {}
    reviews_path = docs_dir / REVIEWS_FILENAME
    if reviews_path.is_file():
        try:
            reviews = load_part_reviews(reviews_path)
        except ValidationError as exc:
            raise ValueError(f"图纸目录复审调参数据校验失败 ({reviews_path}): {exc}") from exc

    updated_at: Optional[str] = None
    if manifest is not None and isinstance(manifest.get("updated_at"), str) and manifest["updated_at"].strip():
        updated_at = manifest["updated_at"].strip()
    elif reviews_path.is_file():
        try:
            mtime = reviews_path.stat().st_mtime
            updated_at = _dt.datetime.fromtimestamp(mtime, tz=_dt.timezone.utc).isoformat(
                timespec="microseconds"
            )
        except OSError:
            updated_at = None

    return manifest, reviews, updated_at


def _resolve_relative_path_checked(
    root_dir: Path,
    rel_raw: object,
    *,
    expect_file: bool,
) -> Tuple[Optional[Path], bool]:
    """Resolve a manifest relative path strictly inside root_dir.

    Returns `(resolved_path_or_None, escaped_or_invalid)` where `escaped_or_invalid=True`
    indicates a traversal, UNC/absolute input, or symlink escape outside `root_dir`.
    """
    if not isinstance(rel_raw, str):
        return None, False
    rel_str = rel_raw.strip()
    if not rel_str:
        return None, False
    if "\x00" in rel_str or rel_str.startswith(("\\\\", "//", "\\/", "/\\")):
        return None, True
    rel_path = Path(rel_str)
    if rel_path.is_absolute() or rel_path.drive or rel_path.root or ".." in rel_path.parts:
        return None, True
    try:
        root_resolved = root_dir.resolve()
        candidate = (root_resolved / rel_path).resolve()
        if str(candidate).startswith(("\\\\", "//", "\\/", "/\\")):
            return None, True
        if not candidate.is_relative_to(root_resolved):
            return None, True
        if expect_file:
            return (candidate if candidate.is_file() else None), False
        return (candidate if candidate.is_dir() else None), False
    except OSError:
        return None, True


def _resolve_local_abs_path(
    raw: object,
    *,
    expect_file: bool,
    confined_to: Optional[Path] = None,
) -> Optional[Path]:
    if not isinstance(raw, str) or not _is_safe_local_path(raw):
        return None
    p = Path(raw.strip())
    try:
        resolved = p.resolve()
        if str(resolved).startswith(("\\\\", "//", "\\/", "/\\")):
            return None
        if confined_to is not None and not resolved.is_relative_to(confined_to.resolve()):
            return None
        if expect_file:
            return resolved if resolved.is_file() else None
        return resolved if resolved.is_dir() else None
    except OSError:
        return None


def _autodiscover_bom_xlsx(root_dir: Path) -> Optional[Path]:
    try:
        root_resolved = root_dir.resolve()
    except OSError:
        return None

    search_dirs = [
        root_dir,
        root_dir / "A4",
        root_dir / "BOM",
        root_dir / "EXCEL",
    ]
    for d in search_dirs:
        if not d.is_dir():
            continue
        try:
            cands = []
            for p in sorted(d.iterdir()):
                if not p.is_file() or p.suffix.lower() != ".xlsx" or p.name.startswith("~$"):
                    continue
                resolved = p.resolve()
                if (
                    str(resolved).startswith(("\\\\", "//", "\\/", "/\\"))
                    or not resolved.is_relative_to(root_resolved)
                    or resolved.suffix.lower() != ".xlsx"
                ):
                    continue
                cands.append(resolved)
        except OSError:
            continue
        if len(cands) == 1:
            return cands[0]
        if len(cands) > 1:
            # Prefer a workbook that is not an exported quote or master summary
            non_export = [
                p for p in cands if "报价单" not in p.name and "总表" not in p.name
            ]
            if len(non_export) == 1:
                return non_export[0]
    return None


def discover_project_in_folder(
    folder: Path,
) -> Optional[Tuple[Path, Optional[Path], Optional[Path]]]:
    """Discover (bom_path, specs_dir, blueprints_dir) from a drawing folder or its `_工艺文档` subfolder."""
    if not _is_safe_local_path(folder):
        return None
    base = Path(folder)
    if not base.is_dir():
        return None

    root_dir = base.parent if base.name == COMPANION_DOCS_DIRNAME else base
    if not root_dir.is_dir():
        return None

    manifest, _reviews, _ts = load_companion_docs(root_dir)

    bom_path: Optional[Path] = None
    specs_dir: Optional[Path] = None
    blueprints_dir: Optional[Path] = None

    if manifest is not None:
        raw_bom_rel = manifest.get("bom_relpath")
        bom_cand, bom_escaped = _resolve_relative_path_checked(
            root_dir, raw_bom_rel, expect_file=True
        )
        if bom_escaped:
            # Fail closed on traversal or symlink escape in bom_relpath
            return None
        if bom_cand is None:
            # Only honor absolute manifest bom_path if strictly confined within root_dir
            bom_cand = _resolve_local_abs_path(
                manifest.get("bom_path"),
                expect_file=True,
                confined_to=root_dir,
            )
        if bom_cand is not None and bom_cand.suffix.lower() == ".xlsx":
            bom_path = bom_cand

        raw_specs_rel = manifest.get("specs_relpath")
        specs_cand, specs_escaped = _resolve_relative_path_checked(
            root_dir, raw_specs_rel, expect_file=False
        )
        if specs_cand is not None:
            specs_dir = specs_cand
        elif not specs_escaped and not str(raw_specs_rel or "").strip():
            specs_dir = _resolve_local_abs_path(manifest.get("specs_dir"), expect_file=False)

        raw_bp_rel = manifest.get("blueprints_relpath")
        bp_cand, bp_escaped = _resolve_relative_path_checked(
            root_dir, raw_bp_rel, expect_file=False
        )
        if bp_cand is not None:
            blueprints_dir = bp_cand
        elif not bp_escaped and not str(raw_bp_rel or "").strip():
            blueprints_dir = _resolve_local_abs_path(
                manifest.get("blueprints_dir"), expect_file=False
            )

    if bom_path is None:
        bom_path = _autodiscover_bom_xlsx(root_dir)

    if bom_path is None:
        return None

    return bom_path, specs_dir, blueprints_dir
