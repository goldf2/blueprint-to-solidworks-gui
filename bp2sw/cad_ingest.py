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
import os
import shutil
import subprocess
import tempfile
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Set, Tuple

from PIL import Image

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
    if os.name == "nt":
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


def _parse_and_render_dxf(dxf_path: str, out_png: str) -> Tuple[int, str]:
    """Parse DXF (with SPLINE/ARC/CIRCLE/TEXT/DIMENSION extraction) and render crisp high-res PNG."""
    import ezdxf
    from ezdxf import bbox as ezdxf_bbox
    from ezdxf import recover as ezdxf_recover
    from ezdxf.addons.drawing import Frontend, RenderContext
    from ezdxf.addons.drawing.config import BackgroundPolicy, ColorPolicy, Configuration
    from ezdxf.addons.drawing.matplotlib import MatplotlibBackend
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    try:
        doc = ezdxf.readfile(dxf_path)
    except Exception:
        doc, _auditor = ezdxf_recover.readfile(dxf_path)

    msp = doc.modelspace()
    counts = {}
    texts: List[str] = []
    circle_dias: List[float] = []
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
            txt = (e.dxf.text or "").strip()
            if txt:
                texts.append(txt)
        elif t == "MTEXT":
            try:
                txt = e.plain_text().replace("\n", " ").strip()
            except Exception:
                txt = (e.text or "").strip()
            if txt:
                texts.append(txt)
        elif t == "DIMENSION":
            try:
                ov = (e.dxf.text or "").strip()
                if ov and ov != "<>":
                    texts.append(ov)
                else:
                    mval = e.get_measurement()
                    if isinstance(mval, (int, float)):
                        texts.append(f"{mval:.2f}")
            except Exception:
                pass

    bbox_str = ""
    try:
        ext = ezdxf_bbox.extents(msp, fast=True)
        if ext.has_data:
            sz = ext.size
            bbox_str = f"外包框={sz.x:.1f}×{sz.y:.1f}mm (X:{ext.extmin.x:.1f}..{ext.extmax.x:.1f}, Y:{ext.extmin.y:.1f}..{ext.extmax.y:.1f})"
    except Exception:
        pass

    # Render crisp white-background black-ink PNG via ezdxf + OO matplotlib Figure (thread/cleanup safe)
    fig = Figure(figsize=(11, 8), dpi=220)
    try:
        FigureCanvasAgg(fig)
        ax = fig.add_axes([0.02, 0.02, 0.96, 0.96])
        ctx = RenderContext(doc)
        backend = MatplotlibBackend(ax)
        cfg = Configuration(background_policy=BackgroundPolicy.WHITE, color_policy=ColorPolicy.BLACK)
        Frontend(ctx, backend, config=cfg).draw_layout(msp, finalize=True)
        ax.set_aspect("equal")
        ax.axis("off")
        fig.savefig(out_png, dpi=220, facecolor="white")
    finally:
        fig.clear()

    parts = []
    if spline_count > 0:
        parts.append(f"含样条曲线 SPLINE={spline_count} 条（支持 SolidWorks 原生 1:1 样条草图导入）")
    ent_brief = ", ".join(f"{k}:{v}" for k, v in sorted(counts.items()) if k in ("SPLINE", "LINE", "ARC", "CIRCLE", "LWPOLYLINE", "POLYLINE", "ELLIPSE", "DIMENSION"))
    if ent_brief:
        parts.append(f"图元[{ent_brief}]")
    if bbox_str:
        parts.append(bbox_str)
    if circle_dias:
        uniq_d = sorted(set(circle_dias))[:10]
        parts.append("圆直径=" + "/".join(f"Ø{d:g}" for d in uniq_d))
    if texts:
        uniq_t = []
        for s in texts:
            if s not in uniq_t:
                uniq_t.append(s)
        parts.append("图面文字=" + " | ".join(uniq_t[:20])[:320])

    return spline_count, "；".join(parts)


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
        spline_count, summary = _parse_and_render_dxf(dxf_path, render_png)
        return IngestResult(
            source_path=ap,
            render_png_path=render_png,
            source_kind=ext.lstrip("."),
            dxf_path=dxf_path,
            has_splines=spline_count > 0,
            spline_count=spline_count,
            vector_summary=summary,
        )

    raise ValueError(f"不支持的文件格式: {ext}")
