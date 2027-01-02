"""Multi-format engineering blueprint & CAD file ingestion:
- Raster images: JPG / PNG / BMP / TIF / WEBP
- Windows Metafiles: WMF / EMF (Pillow + Windows GDI+ fallback supporting all WMF variants)
- AutoCAD Drawings (including NURBS SPLINE curves): DWG (via AutoCAD accoreconsole) / DXF (via ezdxf + matplotlib)
- Autodesk Design Web Format: DWFx (OpenXPS via PyMuPDF) / DWF (ZIP preview extraction + AutoCAD fallback)
- Engineering PDFs: PDF (via PyMuPDF high-DPI render + vector text extraction)
"""

from __future__ import annotations

import ctypes
import glob
import hashlib
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from PIL import Image

logger = logging.getLogger(__name__)

RASTER_EXTS: Set[str] = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}
WMF_EXTS: Set[str] = {".wmf", ".emf"}
CAD_EXTS: Set[str] = {".dwg", ".dxf"}
DWF_EXTS: Set[str] = {".dwf", ".dwfx"}
PDF_EXTS: Set[str] = {".pdf"}
ALL_SUPPORTED_EXTS: Set[str] = RASTER_EXTS | WMF_EXTS | CAD_EXTS | DWF_EXTS | PDF_EXTS

# Priority when a folder contains multiple formats with the exact same stem (e.g. part01.jpg + part01.pdf)
FORMAT_PRIORITY = {
    ".dwg": 1,
    ".dxf": 2,
    ".jpg": 3,
    ".jpeg": 3,
    ".png": 3,
    ".tif": 4,
    ".tiff": 4,
    ".bmp": 4,
    ".webp": 4,
    ".wmf": 5,
    ".emf": 5,
    ".dwfx": 6,
    ".dwf": 7,
    ".pdf": 8,
}


@dataclass
class IngestResult:
    source_path: str
    render_png_path: str
    source_kind: str  # image | wmf | dwg | dxf | dwf | dwfx | pdf
    dxf_path: str = ""
    has_splines: bool = False
    spline_count: int = 0
    vector_summary: str = ""
    part_crop_png_path: str = ""
    title_block_attrs: Dict[str, str] = field(default_factory=dict)


@dataclass
class _DxfParseDetail:
    spline_count: int
    vector_summary: str
    is_vectorized_scan: bool = False
    part_crop_png_path: str = ""
    title_block_attrs: Dict[str, str] = field(default_factory=dict)


_FRAME_BLOCK_RE = re.compile(
    r"(?:圖框|图框|title|frame|border|^a[0-4](?:[-_ ]?(?:圖框|图框))?$)",
    re.IGNORECASE,
)
_MTEXT_STACK_RE = re.compile(r"\\S([^\\;^/#]*)[\^/#]([^\\;]*);")
_MTEXT_PARAM_CODE_RE = re.compile(r"\\[fFHcCWTQAp][^;]*;")
_MTEXT_FONT_OVERRIDE_RE = re.compile(r"\\[fF][^;]*;")
_MTEXT_TOGGLE_CODE_RE = re.compile(r"\\[LlOoKk]")
_AUTOCAD_CTRL_MAP = {
    "c": "Ø",
    "d": "°",
    "p": "±",
    "%": "%",
    "u": "",
    "o": "",
}
_AUTOCAD_CTRL_RE = re.compile(r"%%([cCdDpPuUoO%])")

_TITLE_ATTR_KEY_PRIORITY: Tuple[str, ...] = (
    "件號",
    "件号",
    "圖號",
    "图号",
    "代號",
    "代号",
    "零件名稱",
    "零件名称",
    "名稱",
    "名称",
    "材料",
    "材質",
    "材质",
    "毛胚尺寸",
    "毛坯尺寸",
    "比例",
    "車型",
    "车型",
    "機型",
    "机型",
    "件數",
    "件数",
    "數量",
    "数量",
    "機構",
    "机构",
    "備註",
    "备注",
)


def decode_autocad_text(raw: str) -> str:
    """Decode AutoCAD control codes (%%c/%%d/%%p), stacked tolerances (\\S..^..;), and MTEXT style codes."""
    if not raw:
        return ""
    s = str(raw)
    # Protect literal escaped braces/backslashes before stripping MTEXT braces
    s = s.replace("\\\\", "\x00BS\x00").replace("\\{", "\x00LB\x00").replace("\\}", "\x00RB\x00")
    s = s.replace("\\P", " ").replace("\\~", " ")
    s = _AUTOCAD_CTRL_RE.sub(lambda m: _AUTOCAD_CTRL_MAP.get(m.group(1).lower(), ""), s)

    def _fmt_stack(match: re.Match) -> str:
        top = match.group(1).strip()
        bot = match.group(2).strip()
        if top and bot:
            return f"{top}/{bot}"
        return top or bot

    s = _MTEXT_STACK_RE.sub(_fmt_stack, s)
    s = _MTEXT_PARAM_CODE_RE.sub("", s)
    s = _MTEXT_TOGGLE_CODE_RE.sub("", s)
    s = s.replace("{", "").replace("}", "")
    s = s.replace("\x00LB\x00", "{").replace("\x00RB\x00", "}").replace("\x00BS\x00", "\\")
    s = re.sub(r"[ \t\r\n]+", " ", s).strip()
    return s


def extract_bom_fallback_from_title_attrs(attrs: Dict[str, str]) -> Dict[str, str]:
    """Map decoded DXF INSERT title-block attributes to standard BOM fallback keys."""
    if not attrs:
        return {}
    lowered = {k.strip().lower(): v.strip() for k, v in attrs.items() if k and v and str(v).strip()}

    def _pick(*keys: str) -> str:
        for k in keys:
            val = lowered.get(k.lower(), "")
            if val:
                return val
        return ""

    out: Dict[str, str] = {}
    dno = _pick("件號", "件号", "圖號", "图号", "代號", "代号", "drawing_number", "drawing_no", "dwg_no", "part_no")
    pname = _pick("零件名稱", "零件名称", "名稱", "名称", "part_name", "name")
    mat = _pick("材料", "材質", "材质", "material")
    qty = _pick("件數", "件数", "數量", "数量", "qty", "quantity")
    if dno:
        out["drawing_number"] = dno
    if pname:
        out["part_name"] = pname
    if mat:
        out["material"] = mat
    if qty:
        out["qty"] = qty
    return out


def _detect_vectorized_scan_dxf(counts: Dict[str, int], msp, total_ext) -> bool:
    """Return True when a DXF is a PDF/scan-vectorized drawing whose text & borders became splines."""
    _ = (msp, total_ext)
    n_splines = int(counts.get("SPLINE", 0))
    n_text_dim = (
        int(counts.get("TEXT", 0))
        + int(counts.get("MTEXT", 0))
        + int(counts.get("DIMENSION", 0))
    )
    n_geom = (
        int(counts.get("LINE", 0))
        + int(counts.get("ARC", 0))
        + int(counts.get("CIRCLE", 0))
    )
    return n_splines >= 120 and n_text_dim == 0 and n_geom < n_splines * 0.05


def _is_degenerate_insert(ent) -> bool:
    """Return True when a DXF INSERT has a zero or non-finite axis scale."""
    if ent is None or ent.dxftype() != "INSERT":
        return False
    for attr in ("xscale", "yscale", "zscale"):
        try:
            raw = ent.dxf.get(attr, 1.0)
            val = 1.0 if raw is None else float(raw)
        except (TypeError, ValueError):
            return True
        if (not math.isfinite(val)) or abs(val) < 1e-9:
            return True
    return False


def _sanitize_entity_extrusion(ent) -> None:
    """Reset zero or non-finite OCS extrusion vectors to +Z (0.0, 0.0, 1.0) in memory."""
    if ent is None or not ent.dxf.hasattr("extrusion"):
        return
    try:
        ext = ent.dxf.extrusion
        ex, ey, ez = float(ext[0]), float(ext[1]), float(ext[2])
        norm_sq = ex * ex + ey * ey + ez * ez
        if (not math.isfinite(norm_sq)) or norm_sq < 1e-12:
            ent.dxf.extrusion = (0.0, 0.0, 1.0)
    except Exception as exc:
        logger.debug("Resetting unreadable DXF extrusion on %s: %s", ent.dxftype(), exc)
        try:
            ent.dxf.extrusion = (0.0, 0.0, 1.0)
        except Exception as reset_exc:
            logger.debug("Failed to reset DXF extrusion on %s: %s", ent.dxftype(), reset_exc)


def _sanitize_entity_text_direction(ent) -> None:
    """Reset zero, non-finite, or extrusion-collinear text_direction vectors (e.g. MTEXT) in memory."""
    if ent is None or not ent.dxf.hasattr("text_direction"):
        return
    try:
        ext_raw = ent.dxf.get("extrusion", (0.0, 0.0, 1.0))
        ex, ey, ez = float(ext_raw[0]), float(ext_raw[1]), float(ext_raw[2])
    except Exception:
        ex, ey, ez = 0.0, 0.0, 1.0
    ext_nsq = ex * ex + ey * ey + ez * ez
    if (not math.isfinite(ext_nsq)) or ext_nsq < 1e-12:
        ex, ey, ez = 0.0, 0.0, 1.0

    needs_reset = False
    try:
        td = ent.dxf.text_direction
        tx, ty, tz = float(td[0]), float(td[1]), float(td[2])
        td_nsq = tx * tx + ty * ty + tz * tz
        cx = ey * tz - ez * ty
        cy = ez * tx - ex * tz
        cz = ex * ty - ey * tx
        cross_nsq = cx * cx + cy * cy + cz * cz
        if (
            (not math.isfinite(td_nsq))
            or td_nsq < 1e-12
            or (not math.isfinite(cross_nsq))
            or cross_nsq < 1e-12
        ):
            needs_reset = True
    except Exception as exc:
        logger.debug("Resetting unreadable DXF text_direction on %s: %s", ent.dxftype(), exc)
        needs_reset = True

    if needs_reset:
        try:
            from ezdxf.math import OCS

            safe_dir = OCS((ex, ey, ez)).to_wcs((1.0, 0.0, 0.0))
            ent.dxf.text_direction = (float(safe_dir.x), float(safe_dir.y), float(safe_dir.z))
        except Exception as reset_exc:
            logger.debug("Falling back to +X text_direction on %s: %s", ent.dxftype(), reset_exc)
            try:
                ent.dxf.text_direction = (1.0, 0.0, 0.0)
            except Exception as exc2:
                logger.debug("Failed to reset DXF text_direction on %s: %s", ent.dxftype(), exc2)


def _sanitize_dxf_degenerate_entities(doc) -> None:
    """Sanitize zero/non-finite extrusion & text_direction vectors across modelspace and blocks,
    and delete nested zero-scale INSERTs inside non-layout blocks in memory (safely idempotent)."""
    def _walk(container, *, delete_degenerate_inserts: bool) -> None:
        bad_inserts = []
        for ent in container:
            _sanitize_entity_extrusion(ent)
            _sanitize_entity_text_direction(ent)
            if ent.dxftype() == "INSERT":
                try:
                    for att in ent.attribs:
                        _sanitize_entity_extrusion(att)
                except Exception as exc:
                    logger.debug("Skipping attrib extrusion check on INSERT: %s", exc)
                if delete_degenerate_inserts and _is_degenerate_insert(ent):
                    bad_inserts.append(ent)
        for bad in bad_inserts:
            try:
                container.delete_entity(bad)
            except Exception as exc:
                logger.debug("Failed to delete nested degenerate INSERT in block: %s", exc)

    _walk(doc.modelspace(), delete_degenerate_inserts=False)
    for blk in doc.blocks:
        _walk(blk, delete_degenerate_inserts=not bool(getattr(blk, "is_any_layout", False)))


def _is_frame_insert(ent, total_ext=None) -> bool:
    """Return True if a DXF INSERT entity is a drawing border / title-block frame."""
    if ent is None or ent.dxftype() != "INSERT" or _is_degenerate_insert(ent):
        return False
    layer = str(getattr(ent.dxf, "layer", "") or "").strip().upper()
    if layer == "AM_11":
        return True
    bname = str(getattr(ent.dxf, "name", "") or "").strip()
    if bname and _FRAME_BLOCK_RE.search(bname):
        return True
    if total_ext is not None and getattr(total_ext, "has_data", False):
        try:
            from ezdxf import bbox as ezdxf_bbox

            eb = ezdxf_bbox.extents([ent], fast=True)
            if (
                eb.has_data
                and total_ext.size.x > 1e-6
                and total_ext.size.y > 1e-6
                and eb.size.x >= total_ext.size.x * 0.85
                and eb.size.y >= total_ext.size.y * 0.85
            ):
                return True
        except Exception:
            pass
    return False


def _is_skipped_render_entity(ent) -> bool:
    """Return True for SOLID redaction hatches, WIPEOUT, IMAGE, OLE2FRAME (preserves ANSI hatches)."""
    et = ent.dxftype()
    if et in ("WIPEOUT", "IMAGE", "OLE2FRAME"):
        return True
    if et == "HATCH":
        solid_fill = bool(getattr(ent.dxf, "solid_fill", 0))
        pattern_name = str(getattr(ent.dxf, "pattern_name", "") or "").strip().upper()
        if solid_fill and pattern_name == "SOLID":
            return True
    return False


def _locate_windows_cjk_font() -> Optional[str]:
    """Return best installed CJK font filename on Windows for ezdxf + matplotlib rendering."""
    fonts_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    for fname in ("msyh.ttc", "msyh.ttf", "simhei.ttf", "simsun.ttc"):
        if (fonts_dir / fname).is_file():
            return fname
    return None


def _patch_doc_cjk_fonts_and_strip_logo_hatches(
    doc,
    frame_block_names: Optional[Set[str]] = None,
) -> None:
    """Rewrite DXF text styles to an installed CJK font, strip MTEXT inline font overrides,
    and remove SOLID logo redaction hatches inside frame blocks (in memory only)."""
    cjk_font = _locate_windows_cjk_font()
    if cjk_font:
        for st in doc.styles:
            try:
                cur_font = str(getattr(st.dxf, "font", "") or "").lower()
                if "gdt" in cur_font:
                    continue
                st.dxf.font = cjk_font
                if hasattr(st.dxf, "bigfont"):
                    st.dxf.bigfont = ""
            except Exception:
                continue

    def _clean_mtext_in_layout(layout) -> None:
        for ent in layout:
            if ent.dxftype() == "MTEXT":
                try:
                    raw_t = ent.text or ""
                    cleaned_t = _MTEXT_FONT_OVERRIDE_RE.sub("", raw_t)
                    if cleaned_t != raw_t:
                        ent.text = cleaned_t
                except Exception:
                    continue

    extra_frame_blocks = {n.strip().lower() for n in (frame_block_names or ()) if n and n.strip()}
    _clean_mtext_in_layout(doc.modelspace())
    for blk in doc.blocks:
        if blk.is_any_layout:
            continue
        _clean_mtext_in_layout(blk)
        # Strip SOLID logo redaction hatches inside frame blocks while preserving ANSI hatches
        blk_name = blk.name or ""
        if _FRAME_BLOCK_RE.search(blk_name) or blk_name.strip().lower() in extra_frame_blocks:
            solid_hatches = [be for be in blk if _is_skipped_render_entity(be)]
            for sh in solid_hatches:
                try:
                    blk.delete_entity(sh)
                except Exception:
                    pass


def _render_dxf_layout_to_png(
    doc,
    msp,
    out_png: str,
    target_ext,
    filter_func=None,
    target_max_px: int = 2600,
    pad_frac: float = 0.03,
) -> None:
    """Render DXF modelspace to a crisp aspect-matched white-background PNG."""
    import matplotlib
    from ezdxf.addons.drawing import Frontend, RenderContext
    from ezdxf.addons.drawing.config import BackgroundPolicy, ColorPolicy, Configuration
    from ezdxf.addons.drawing.matplotlib import MatplotlibBackend
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    matplotlib.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "SimSun", "DejaVu Sans"]
    matplotlib.rcParams["axes.unicode_minus"] = False

    dpi = 220
    max_in = float(target_max_px) / float(dpi)
    if target_ext is not None and getattr(target_ext, "has_data", False):
        w = max(float(target_ext.size.x), 1e-3)
        h = max(float(target_ext.size.y), 1e-3)
        if w >= h:
            fig_w = max_in
            fig_h = min(max_in, max(3.5, max_in * (h / w)))
        else:
            fig_h = max_in
            fig_w = min(max_in, max(3.5, max_in * (w / h)))
    else:
        fig_w, fig_h = 11.0, 8.0

    fig = Figure(figsize=(fig_w, fig_h), dpi=dpi)
    try:
        FigureCanvasAgg(fig)
        ax = fig.add_axes([0.015, 0.015, 0.97, 0.97])
        ctx = RenderContext(doc)
        backend = MatplotlibBackend(ax, adjust_figure=False)
        cfg = Configuration(background_policy=BackgroundPolicy.WHITE, color_policy=ColorPolicy.BLACK)
        Frontend(ctx, backend, config=cfg).draw_layout(msp, finalize=True, filter_func=filter_func)
        if target_ext is not None and getattr(target_ext, "has_data", False):
            w = max(float(target_ext.size.x), 1e-3)
            h = max(float(target_ext.size.y), 1e-3)
            px = w * pad_frac
            py = h * pad_frac
            ax.set_xlim(float(target_ext.extmin.x) - px, float(target_ext.extmax.x) + px)
            ax.set_ylim(float(target_ext.extmin.y) - py, float(target_ext.extmax.y) + py)
        ax.set_aspect("equal")
        ax.axis("off")
        Path(out_png).parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(out_png, dpi=dpi, facecolor="white")
    finally:
        fig.clear()


def find_accoreconsole() -> Optional[str]:
    """Locate Autodesk AutoCAD headless Core Console (`accoreconsole.exe`) on Windows."""
    cands = sorted(
        glob.glob(r"C:\Program Files\Autodesk\AutoCAD *\accoreconsole.exe"),
        reverse=True,
    )
    for c in cands:
        if os.path.isfile(c):
            return c
    return shutil.which("accoreconsole.exe")


def _create_ascii_staging_dir() -> Path:
    """Create a temporary staging directory whose path is pure ASCII when possible for AutoCAD .scr."""
    p = Path(tempfile.mkdtemp(prefix="bp2sw_cad_"))
    if str(p).isascii():
        return p
    if sys.platform != "win32":
        return p
    if sys.platform == "win32" and hasattr(ctypes, "windll"):
        try:
            buf = ctypes.create_unicode_buffer(32768)
            res = ctypes.windll.kernel32.GetShortPathNameW(str(p), buf, len(buf))
            if res > 0:
                short_p = Path(buf.value)
                if str(short_p).isascii() and short_p.is_dir():
                    return short_p
        except Exception:
            pass
    try:
        shutil.rmtree(p, ignore_errors=True)
    except OSError:
        pass
    public_base = Path(os.environ.get("SystemDrive", "C:") + "\\") / "Users" / "Public"
    fallback = public_base / f"bp2sw_cad_{uuid.uuid4().hex[:8]}"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def _file_cache_key(path: str) -> str:
    st = os.stat(path)
    raw = f"{os.path.abspath(path).lower()}|{st.st_size}|{int(st.st_mtime)}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def _render_wmf_emf(src_path: str, out_png: str) -> None:
    """Render any WMF (Aldus Placeable OR raw standard WMF) / EMF cleanly onto white high-res PNG."""
    # 1. Try Pillow first (fast for Placeable WMF & EMF)
    try:
        with Image.open(src_path) as im:
            try:
                im.load(dpi=250)
            except TypeError:
                im.load()
            rgb = Image.new("RGB", im.size, (255, 255, 255))
            if im.mode in ("RGBA", "LA"):
                rgb.paste(im, mask=im.split()[-1])
            else:
                rgb.paste(im.convert("RGB"))
            rgb.save(out_png, format="PNG")
            return
    except Exception:
        pass

    # 2. Windows GDI+ via .NET System.Drawing (supports ALL raw/placeable WMF & EMF files natively!)
    ps_cmd = (
        "Add-Type -AssemblyName System.Drawing; "
        "$img = [System.Drawing.Image]::FromFile($env:BP2SW_WMF_SRC); "
        "$w = [Math]::Max(2000, [Math]::Min(3600, $img.Width * 2)); "
        "$h = [int]([Math]::Round($w * ($img.Height / [double][Math]::Max(1, $img.Width)))); "
        "$h = [Math]::Max(400, [Math]::Min(3600, $h)); "
        "$bmp = New-Object System.Drawing.Bitmap($w, $h); "
        "$g = [System.Drawing.Graphics]::FromImage($bmp); "
        "$g.Clear([System.Drawing.Color]::White); "
        "$g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::HighQuality; "
        "$g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic; "
        "$g.DrawImage($img, 0, 0, $w, $h); "
        "$bmp.Save($env:BP2SW_WMF_OUT, [System.Drawing.Imaging.ImageFormat]::Png); "
        "$g.Dispose(); $bmp.Dispose(); $img.Dispose();"
    )
    ps_env = {
        **os.environ,
        "BP2SW_WMF_SRC": os.path.abspath(src_path),
        "BP2SW_WMF_OUT": os.path.abspath(out_png),
    }
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        env=ps_env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0 or not os.path.exists(out_png):
        raise RuntimeError(f"WMF/EMF 渲染失败: {(proc.stderr or proc.stdout)[:300]}")


def _render_pdf_or_dwfx(src_path: str, out_png: str) -> Tuple[str, bool]:
    """Render first page of PDF or DWFx (OpenXPS) via PyMuPDF and extract embedded vector text."""
    import pymupdf

    doc = pymupdf.open(src_path)
    try:
        if len(doc) == 0:
            raise RuntimeError("文档不包含任何页面。")
        page = doc[0]
        rect = page.rect
        max_pt = max(rect.width, rect.height, 1.0)
        scale = min(3.2, max(1.8, 2400.0 / max_pt))
        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
        pix.save(out_png)
        raw_txt = " ".join(line.strip() for line in page.get_text("text").splitlines() if line.strip())
        summary = f"矢量文本摘录({len(doc)}页): {raw_txt[:450]}" if raw_txt else f"共 {len(doc)} 页（扫描图/无内嵌文本）"
        return summary, True
    finally:
        doc.close()


def _render_dwf(src_path: str, out_png: str, cache_dir: Path, key: str) -> str:
    """Ingest DWFx (OpenXPS) or legacy DWF (v6 ZIP preview / XPS / AutoCAD fallback)."""
    ext = Path(src_path).suffix.lower()

    # 1. DWFx (OpenXPS) -> PyMuPDF handles natively!
    if ext == ".dwfx":
        try:
            summary, _ = _render_pdf_or_dwfx(src_path, out_png)
            return f"DWFx OpenXPS 矢量文档 | {summary}"
        except Exception:
            pass

    # 2. ZIP-based DWF / DWFx: inspect for embedded XPS or largest high-res PNG/JPG sheet preview
    if zipfile.is_zipfile(src_path):
        with zipfile.ZipFile(src_path, "r") as zf:
            names = zf.namelist()
            # Check embedded raster images (prefer highest resolution non-tiny thumbnail)
            best_img = None
            best_pixels = 0
            for nm in names:
                low = nm.lower()
                if low.endswith((".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp")):
                    try:
                        data = zf.read(nm)
                        from io import BytesIO

                        with Image.open(BytesIO(data)) as im:
                            px = im.width * im.height
                            if px > best_pixels:
                                best_pixels = px
                                best_img = (nm, data, im.size)
                    except Exception:
                        continue
            if best_img and best_pixels >= 120_000:
                from io import BytesIO

                with Image.open(BytesIO(best_img[1])) as im:
                    im.convert("RGB").save(out_png, format="PNG")
                return f"DWF 封装内嵌高清图 ({best_img[2][0]}×{best_img[2][1]}, {Path(best_img[0]).name})"

    # 3. Try PyMuPDF generically (in case a .dwf is actually DWFx/XPS renamed)
    try:
        summary, _ = _render_pdf_or_dwfx(src_path, out_png)
        return f"DWF 文档 | {summary}"
    except Exception:
        pass

    # 4. AutoCAD 2022 headless accoreconsole fallback: attach DWF & plot/pngout
    acc = find_accoreconsole()
    if acc:
        stage_dir = _create_ascii_staging_dir()
        tmp_dwf = stage_dir / f"in_{key}{ext}"
        tmp_scr = stage_dir / f"dwf_{key}.scr"
        tmp_png_ascii = stage_dir / f"dwf_{key}_raw.png"
        try:
            shutil.copy2(src_path, tmp_dwf)
            tmp_scr.write_text(
                f'_-DWFATTACH\n"{tmp_dwf}"\n1\n0,0\n1\n0\n_.ZOOM\n_E\n_.PNGOUT\n"{tmp_png_ascii}"\n_ALL\n\n_.QUIT\n_Y\n',
                encoding="ascii",
            )
            subprocess.run(
                [acc, "/s", str(tmp_scr)],
                capture_output=True,
                timeout=45,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if tmp_png_ascii.exists() and tmp_png_ascii.stat().st_size > 500:
                Path(out_png).parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(tmp_png_ascii), out_png)
                return "通过 AutoCAD Core Console 渲染 DWF 成功"
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)

    # Last-resort small thumbnail from ZIP if anything existed
    if zipfile.is_zipfile(src_path):
        with zipfile.ZipFile(src_path, "r") as zf:
            for nm in zf.namelist():
                if nm.lower().endswith((".png", ".jpg", ".jpeg")):
                    from io import BytesIO

                    with Image.open(BytesIO(zf.read(nm))) as im:
                        im.convert("RGB").save(out_png, format="PNG")
                    return f"DWF 内嵌预览图 ({im.width}×{im.height}，建议导出为 DWFx 或 DWG 以获更高精度)"

    raise RuntimeError(
        "无法解析此旧版二进制 .dwf 文件（不含内嵌预览且 AutoCAD 渲染未出图）。建议在 AutoCAD 中另存为 .dwg / .dxf / .dwfx 后导入。"
    )


def _convert_dwg_to_dxf(src_dwg: str, out_dxf: str, cache_dir: Path, key: str) -> str:
    """Convert binary AutoCAD DWG (preserving SPLINE NURBS curves & annotations) -> ASCII DXF via accoreconsole."""
    acc = find_accoreconsole()
    if not acc:
        raise RuntimeError(
            "未检测到 AutoCAD Core Console (accoreconsole.exe)，无法直接转换二进制 .dwg。"
            "请安装 AutoCAD 或先将图纸另存为 .dxf 导入。"
        )

    # Copy to pure-ASCII staging directory so AutoCAD .scr handles non-ASCII folder/file names cleanly
    stage_dir = _create_ascii_staging_dir()
    tmp_dwg = stage_dir / f"in_{key}.dwg"
    tmp_dxf = stage_dir / f"out_{key}.dxf"
    tmp_scr = stage_dir / f"conv_{key}.scr"
    try:
        shutil.copy2(src_dwg, tmp_dwg)
        tmp_scr.write_text(f'_.DXFOUT\n"{tmp_dxf}"\n16\n_.QUIT\n_Y\n', encoding="ascii")
        proc = subprocess.run(
            [acc, "/i", str(tmp_dwg), "/s", str(tmp_scr)],
            capture_output=True,
            text=True,
            encoding="utf-16-le",
            errors="replace",
            timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if not tmp_dxf.exists() or tmp_dxf.stat().st_size < 100:
            raise RuntimeError(f"AutoCAD 转换 DWG->DXF 失败 (exit {proc.returncode}): {(proc.stdout or proc.stderr)[-400:]}")
        Path(out_dxf).parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(tmp_dxf), out_dxf)
        return out_dxf
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


def _parse_and_render_dxf_detailed(
    dxf_path: str,
    out_png: str,
    part_crop_png: Optional[str] = None,
) -> _DxfParseDetail:
    """Parse DXF (with title-block INSERT.attribs, fake-spline detection, CJK font fix,
    solid logo-hatch stripping, and optional zoomed part-only crop render)."""
    import ezdxf
    from ezdxf import bbox as ezdxf_bbox
    from ezdxf import recover as ezdxf_recover

    try:
        doc = ezdxf.readfile(dxf_path)
    except Exception:
        doc, _auditor = ezdxf_recover.readfile(dxf_path)

    _sanitize_dxf_degenerate_entities(doc)

    msp = doc.modelspace()
    counts: Dict[str, int] = {}
    texts: List[str] = []
    circle_dias: List[float] = []
    title_block_attrs: Dict[str, str] = {}
    spline_count = 0

    for e in msp:
        t = e.dxftype()
        counts[t] = counts.get(t, 0) + 1
        if t == "SPLINE":
            spline_count += 1
        elif t == "CIRCLE":
            try:
                circle_dias.append(round(float(e.dxf.radius) * 2.0, 2))
            except Exception:
                pass
        elif t == "TEXT":
            txt = decode_autocad_text(e.dxf.text or "")
            if txt:
                texts.append(txt)
        elif t == "MTEXT":
            try:
                raw_m = e.plain_text()
            except Exception:
                raw_m = e.text or ""
            txt = decode_autocad_text(raw_m)
            if txt:
                texts.append(txt)
        elif t == "DIMENSION":
            try:
                ov = decode_autocad_text(e.dxf.text or "")
                if ov and ov != "<>":
                    texts.append(ov)
                else:
                    mval = e.get_measurement()
                    if isinstance(mval, (int, float)):
                        texts.append(f"{mval:.2f}")
            except Exception:
                pass
        elif t == "INSERT":
            try:
                for att in e.attribs:
                    tag = str(getattr(att.dxf, "tag", "") or "").strip()
                    val = decode_autocad_text(getattr(att.dxf, "text", "") or "")
                    if tag and val and not title_block_attrs.get(tag):
                        title_block_attrs[tag] = val
            except Exception:
                pass

    valid_bbox_ents = [e for e in msp if not _is_degenerate_insert(e)]
    total_ext = None
    if valid_bbox_ents:
        try:
            total_ext = ezdxf_bbox.extents(valid_bbox_ents, fast=True)
        except Exception:
            total_ext = None

    is_vectorized_scan = _detect_vectorized_scan_dxf(counts, msp, total_ext)
    effective_spline_count = 0 if is_vectorized_scan else spline_count

    # Identify frame/title-block INSERT entities & compute part-only vector bbox
    frame_ent_ids: Set[int] = set()
    frame_block_names: Set[str] = set()
    stray_zone_ent_ids: Set[int] = set()
    for e in msp:
        if _is_frame_insert(e, total_ext):
            frame_ent_ids.add(id(e))
            bname = str(getattr(e.dxf, "name", "") or "").strip()
            if bname:
                frame_block_names.add(bname)

    has_frames = bool(frame_ent_ids)
    # Collect bboxes of skipped SOLID redaction hatches so their empty boundary rectangles
    # are also excluded from part-only bbox & crop when frame inserts exist.
    solid_hatch_boxes: List[Tuple[float, float, float, float]] = []
    if has_frames:
        for e in msp:
            if e.dxftype() == "HATCH" and _is_skipped_render_entity(e):
                try:
                    hb = ezdxf_bbox.extents([e], fast=True)
                    if hb.has_data:
                        solid_hatch_boxes.append(
                            (float(hb.extmin.x), float(hb.extmin.y), float(hb.extmax.x), float(hb.extmax.y))
                        )
                except Exception:
                    pass

    part_ents = []
    if total_ext is not None and total_ext.has_data:
        bot_zone_y = float(total_ext.extmin.y) + float(total_ext.size.y) * 0.20
        tl_zone_y = float(total_ext.extmin.y) + float(total_ext.size.y) * 0.72
        tl_zone_x = float(total_ext.extmin.x) + float(total_ext.size.x) * 0.45
    else:
        bot_zone_y = tl_zone_y = tl_zone_x = 0.0

    for e in msp:
        if _is_degenerate_insert(e):
            continue
        if id(e) in frame_ent_ids:
            continue
        layer_u = str(getattr(e.dxf, "layer", "") or "").strip().upper()
        if layer_u == "AM_11":
            continue
        if _is_skipped_render_entity(e):
            continue
        if has_frames and solid_hatch_boxes and e.dxftype() in ("LWPOLYLINE", "POLYLINE"):
            try:
                eb_pl = ezdxf_bbox.extents([e], fast=True)
                if eb_pl.has_data:
                    if any(
                        abs(float(eb_pl.extmin.x) - hx0) <= 2.0
                        and abs(float(eb_pl.extmin.y) - hy0) <= 2.0
                        and abs(float(eb_pl.extmax.x) - hx1) <= 2.0
                        and abs(float(eb_pl.extmax.y) - hy1) <= 2.0
                        for hx0, hy0, hx1, hy1 in solid_hatch_boxes
                    ):
                        stray_zone_ent_ids.add(id(e))
                        continue
            except Exception:
                pass
        if has_frames and total_ext is not None and total_ext.has_data:
            et = e.dxftype()
            is_stray_candidate = et in ("TEXT", "MTEXT")
            if et == "INSERT":
                try:
                    eb_ins = ezdxf_bbox.extents([e], fast=True)
                    if (
                        eb_ins.has_data
                        and eb_ins.size.x <= total_ext.size.x * 0.03
                        and eb_ins.size.y <= total_ext.size.y * 0.03
                    ):
                        is_stray_candidate = True
                except Exception:
                    pass
            if is_stray_candidate:
                try:
                    eb = ezdxf_bbox.extents([e], fast=True)
                    if eb.has_data:
                        in_bottom_tb = float(eb.extmax.y) <= bot_zone_y
                        in_top_left_proc = float(eb.extmin.y) >= tl_zone_y and float(eb.extmax.x) <= tl_zone_x
                        if in_bottom_tb or in_top_left_proc:
                            stray_zone_ent_ids.add(id(e))
                            continue
                except Exception:
                    pass
        part_ents.append(e)

    part_ext = None
    if has_frames and part_ents:
        try:
            part_ext = ezdxf_bbox.extents(part_ents, fast=True)
        except Exception:
            part_ext = None

    # Patch CJK fonts & strip SOLID logo redaction hatches inside frame blocks before rendering
    _patch_doc_cjk_fonts_and_strip_logo_hatches(doc, frame_block_names=frame_block_names)

    # Full-sheet render (skips degenerate INSERTs, SOLID redaction hatches, WIPEOUT, IMAGE, OLE2FRAME)
    def _full_filter(ent) -> bool:
        return (not _is_degenerate_insert(ent)) and (not _is_skipped_render_entity(ent))

    _render_dxf_layout_to_png(
        doc,
        msp,
        out_png,
        total_ext,
        filter_func=_full_filter,
        target_max_px=2600,
        pad_frac=0.025,
    )

    # Optional zoomed part-only render when frame inserts exist and part bbox is meaningfully tighter
    actual_part_crop_png = ""
    if (
        part_crop_png
        and has_frames
        and total_ext is not None
        and total_ext.has_data
        and part_ext is not None
        and part_ext.has_data
    ):
        total_area = max(float(total_ext.size.x) * float(total_ext.size.y), 1e-6)
        part_area = float(part_ext.size.x) * float(part_ext.size.y)
        area_ratio = part_area / total_area
        if 0.05 <= area_ratio <= 0.85:
            def _part_only_filter(ent) -> bool:
                if _is_degenerate_insert(ent):
                    return False
                if id(ent) in frame_ent_ids or id(ent) in stray_zone_ent_ids:
                    return False
                if str(getattr(ent.dxf, "layer", "") or "").strip().upper() == "AM_11":
                    return False
                return not _is_skipped_render_entity(ent)

            _render_dxf_layout_to_png(
                doc,
                msp,
                part_crop_png,
                part_ext,
                filter_func=_part_only_filter,
                target_max_px=2600,
                pad_frac=0.05,
            )
            actual_part_crop_png = part_crop_png

    # Compose structured vector summary (title-block attrs FIRST for instant AI grounding!)
    parts: List[str] = []
    if title_block_attrs:
        ordered_pairs: List[str] = []
        seen_keys: Set[str] = set()
        for k in _TITLE_ATTR_KEY_PRIORITY:
            if k in title_block_attrs and title_block_attrs[k]:
                ordered_pairs.append(f"{k}={title_block_attrs[k]}")
                seen_keys.add(k)
        for k, v in title_block_attrs.items():
            if k not in seen_keys and v:
                ordered_pairs.append(f"{k}={v}")
        if ordered_pairs:
            parts.append("标题栏属性[" + ", ".join(ordered_pairs[:12]) + "]")

    if is_vectorized_scan:
        parts.append("矢量化转曲DWG（文字与图框已转为样条，非3D轮廓样条，请按常规蓝图识别）")
    elif effective_spline_count > 0:
        parts.append(f"含样条曲线 SPLINE={effective_spline_count} 条（支持 SolidWorks 原生 1:1 样条草图导入）")

    ent_brief = ", ".join(
        f"{k}:{v}"
        for k, v in sorted(counts.items())
        if k in ("SPLINE", "LINE", "ARC", "CIRCLE", "LWPOLYLINE", "POLYLINE", "ELLIPSE", "DIMENSION")
    )
    if ent_brief:
        parts.append(f"图元[{ent_brief}]")

    if part_ext is not None and part_ext.has_data:
        psz = part_ext.size
        parts.append(
            f"零件图元外包框={psz.x:.1f}×{psz.y:.1f}mm "
            f"(X:{part_ext.extmin.x:.1f}..{part_ext.extmax.x:.1f}, Y:{part_ext.extmin.y:.1f}..{part_ext.extmax.y:.1f})"
        )
        if total_ext is not None and total_ext.has_data:
            tsz = total_ext.size
            parts.append(f"图框外包框={tsz.x:.1f}×{tsz.y:.1f}mm")
    elif total_ext is not None and total_ext.has_data:
        sz = total_ext.size
        parts.append(
            f"外包框={sz.x:.1f}×{sz.y:.1f}mm "
            f"(X:{total_ext.extmin.x:.1f}..{total_ext.extmax.x:.1f}, Y:{total_ext.extmin.y:.1f}..{total_ext.extmax.y:.1f})"
        )

    if circle_dias:
        uniq_d = sorted(set(circle_dias))[:10]
        parts.append("圆直径=" + "/".join(f"Ø{d:g}" for d in uniq_d))
    if texts:
        uniq_t: List[str] = []
        for s in texts:
            if s not in uniq_t:
                uniq_t.append(s)
        parts.append("图面文字=" + " | ".join(uniq_t[:20])[:320])

    return _DxfParseDetail(
        spline_count=effective_spline_count,
        vector_summary="；".join(parts),
        is_vectorized_scan=is_vectorized_scan,
        part_crop_png_path=actual_part_crop_png,
        title_block_attrs=title_block_attrs,
    )


def _parse_and_render_dxf(dxf_path: str, out_png: str) -> Tuple[int, str]:
    """Parse DXF (with SPLINE/ARC/CIRCLE/TEXT/DIMENSION extraction) and render crisp high-res PNG."""
    detail = _parse_and_render_dxf_detailed(dxf_path, out_png, part_crop_png=None)
    return detail.spline_count, detail.vector_summary


def ingest_source_file(source_path: str, output_dir: str) -> IngestResult:
    """
    Normalize any supported blueprint/CAD input (JPG/PNG/WMF/EMF/DWG/DXF/DWF/DWFx/PDF)
    into a viewable high-res PNG + optional DXF vector path + structured CAD summary.
    """
    ap = os.path.abspath(source_path)
    ext = Path(ap).suffix.lower()
    if ext in RASTER_EXTS:
        return IngestResult(source_path=ap, render_png_path=ap, source_kind="image")

    cache_dir = Path(output_dir) / "_cad_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    key = _file_cache_key(ap)
    render_png = str(cache_dir / f"render_{key}.png")

    if ext in WMF_EXTS:
        if not os.path.exists(render_png):
            _render_wmf_emf(ap, render_png)
        return IngestResult(
            source_path=ap,
            render_png_path=render_png,
            source_kind="wmf",
            vector_summary=f"Windows 矢量图元文件 ({ext.upper()}) 已高清栅格化",
        )

    if ext in PDF_EXTS:
        summary, _ = _render_pdf_or_dwfx(ap, render_png)
        return IngestResult(
            source_path=ap,
            render_png_path=render_png,
            source_kind="pdf",
            vector_summary=summary,
        )

    if ext in DWF_EXTS:
        summary = _render_dwf(ap, render_png, cache_dir, key)
        return IngestResult(
            source_path=ap,
            render_png_path=render_png,
            source_kind=ext.lstrip("."),
            vector_summary=summary,
        )

    if ext in CAD_EXTS:
        dxf_path = ap
        if ext == ".dwg":
            cached_dxf = str(cache_dir / f"cad_{key}.dxf")
            if not os.path.exists(cached_dxf):
                _convert_dwg_to_dxf(ap, cached_dxf, cache_dir, key)
            dxf_path = cached_dxf
        part_crop_png = str(cache_dir / f"part_{key}.png")
        detail = _parse_and_render_dxf_detailed(dxf_path, render_png, part_crop_png=part_crop_png)
        return IngestResult(
            source_path=ap,
            render_png_path=render_png,
            source_kind=ext.lstrip("."),
            dxf_path="" if detail.is_vectorized_scan else dxf_path,
            has_splines=(not detail.is_vectorized_scan) and detail.spline_count > 0,
            spline_count=0 if detail.is_vectorized_scan else detail.spline_count,
            vector_summary=detail.vector_summary,
            part_crop_png_path=detail.part_crop_png_path,
            title_block_attrs=detail.title_block_attrs,
        )

    raise ValueError(f"不支持的文件格式: {ext}")
