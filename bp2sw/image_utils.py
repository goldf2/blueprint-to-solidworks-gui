"""Image loading, rotation, thumbnail, and base64 encoding helpers."""

from __future__ import annotations

import base64
import io
import logging
import math
import os
import tempfile
from collections import deque
from pathlib import Path
from typing import List, Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageOps

logger = logging.getLogger(__name__)

SAFE_MAX_IMAGE_PIXELS = 500_000_000
Image.MAX_IMAGE_PIXELS = max(Image.MAX_IMAGE_PIXELS or 0, SAFE_MAX_IMAGE_PIXELS)


def load_oriented_pil_image(
    image_path: str,
    rotation_cw_deg: int = 0,
    max_side: Optional[int] = None,
) -> Image.Image:
    """Load an image, apply EXIF orientation, rotate clockwise, and optionally downscale."""
    with Image.open(image_path) as raw:
        img = ImageOps.exif_transpose(raw)
        deg = rotation_cw_deg % 360
        if deg == 90:
            img = img.transpose(Image.Transpose.ROTATE_270)
        elif deg == 180:
            img = img.transpose(Image.Transpose.ROTATE_180)
        elif deg == 270:
            img = img.transpose(Image.Transpose.ROTATE_90)
        if max_side is not None and max_side > 0 and max(img.width, img.height) > max_side:
            scale = max_side / float(max(img.width, img.height))
            new_w = max(1, int(round(img.width * scale)))
            new_h = max(1, int(round(img.height * scale)))
            img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        return img.convert("RGB")


def image_to_base64_png(
    image_path: str,
    rotation_cw_deg: int = 0,
    max_side: int = 2400,
) -> Tuple[str, str]:
    """Return (base64_str, mime_type) of an oriented image resized cleanly for Gemini vision."""
    img = load_oriented_pil_image(image_path, rotation_cw_deg, max_side=max_side)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
    return b64, "image/png"


def save_oriented_copy(
    image_path: str,
    dst_path: str,
    rotation_cw_deg: int = 0,
    max_side: Optional[int] = 3200,
) -> str:
    """Save an oriented PNG copy for external preview or side-by-side comparison."""
    Path(dst_path).parent.mkdir(parents=True, exist_ok=True)
    img = load_oriented_pil_image(image_path, rotation_cw_deg, max_side=max_side)
    img.save(dst_path, format="PNG", optimize=True)
    return dst_path


def _sliding_band_row_density(mask: np.ndarray, band: int) -> np.ndarray:
    """Fraction of columns with any True pixel inside a vertical sliding band of height `band`."""
    h, w = mask.shape
    if h == 0 or w == 0:
        return np.zeros(h, dtype=np.float32)
    half = max(0, band // 2)
    cs = np.zeros((h + 1, w), dtype=np.int32)
    np.cumsum(mask, axis=0, out=cs[1:])
    idx = np.arange(h)
    r0 = np.maximum(0, idx - half)
    r1 = np.minimum(h, idx + half + 1)
    return ((cs[r1] - cs[r0]) > 0).mean(axis=1).astype(np.float32)


def _sliding_band_col_density(mask: np.ndarray, band: int) -> np.ndarray:
    """Fraction of rows with any True pixel inside a horizontal sliding band of width `band`."""
    h, w = mask.shape
    if h == 0 or w == 0:
        return np.zeros(w, dtype=np.float32)
    half = max(0, band // 2)
    cs = np.zeros((h, w + 1), dtype=np.int32)
    np.cumsum(mask, axis=1, out=cs[:, 1:])
    idx = np.arange(w)
    c0 = np.maximum(0, idx - half)
    c1 = np.minimum(w, idx + half + 1)
    return ((cs[:, c1] - cs[:, c0]) > 0).mean(axis=0).astype(np.float32)


def _count_contiguous_runs(indices: np.ndarray, min_gap: int = 4) -> int:
    """Count distinct horizontal/vertical rule peaks separated by at least `min_gap` pixels."""
    if indices.size == 0:
        return 0
    runs = 1
    prev = int(indices[0])
    for v in indices[1:]:
        iv = int(v)
        if iv - prev > min_gap:
            runs += 1
        prev = iv
    return runs


def _dilate_bool_grid(grid: np.ndarray, radius: int) -> np.ndarray:
    """Pure-NumPy box dilation of a 2D boolean grid by `radius` cells."""
    gh, gw = grid.shape
    if gh == 0 or gw == 0 or radius <= 0:
        return grid.copy()
    pad = np.pad(grid.astype(np.int32), radius, mode="constant", constant_values=0)
    # 2D integral image for O(gh*gw) box sum
    ii = np.zeros((pad.shape[0] + 1, pad.shape[1] + 1), dtype=np.int32)
    ii[1:, 1:] = np.cumsum(np.cumsum(pad, axis=0), axis=1)
    k = 2 * radius + 1
    box_sum = ii[k:, k:] - ii[:-k, k:] - ii[k:, :-k] + ii[:-k, :-k]
    return box_sum > 0


def detect_part_region_bbox(img: Image.Image) -> Optional[Tuple[int, int, int, int]]:
    """Detect the tight bounding box `(x0, y0, x1, y1)` of part views & dimensions,
    stripping outer sheet frames, revision strips, bottom title blocks, and top-left process tables.

    Returns `None` (fail-safe) when no meaningfully tighter crop is safely detected.
    """
    orig_w, orig_h = img.size
    if orig_w < 64 or orig_h < 64:
        return None

    work_max = 1200.0
    scale = min(1.0, work_max / float(max(orig_w, orig_h)))
    ww = max(1, int(round(orig_w * scale)))
    wh = max(1, int(round(orig_h * scale)))

    gray_img = img.convert("L")
    if (ww, wh) != (orig_w, orig_h):
        gray_img = gray_img.resize((ww, wh), Image.Resampling.BILINEAR)
    gray = np.asarray(gray_img, dtype=np.float32)

    bg = float(np.percentile(gray, 90))
    thr = float(np.clip(bg - 38.0, 120.0, 220.0))
    ink = gray < thr
    if int(ink.sum()) < 25:
        return None

    # 1. Skew-tolerant outer border detection with strict > 0.78 zero-clip guard
    row_d13 = _sliding_band_row_density(ink, band=13)
    col_d13 = _sliding_band_col_density(ink, band=13)

    m_top = max(1, int(wh * 0.10))
    m_bot = min(wh - 1, int(wh * 0.90))
    m_left = max(1, int(ww * 0.10))
    m_right = min(ww - 1, int(ww * 0.90))

    top_hits = np.where(row_d13[:m_top] > 0.78)[0]
    bot_hits = np.where(row_d13[m_bot:] > 0.78)[0]
    left_hits = np.where(col_d13[:m_left] > 0.78)[0]
    right_hits = np.where(col_d13[m_right:] > 0.78)[0]

    inner_top = min(m_top + 10, int(top_hits[-1]) + 8) if top_hits.size > 0 else 0
    inner_bot = max(m_bot - 10, m_bot + int(bot_hits[0]) - 8) if bot_hits.size > 0 else wh
    inner_left = min(m_left + 10, int(left_hits[-1]) + 8) if left_hits.size > 0 else 0
    inner_right = max(m_right - 10, m_right + int(right_hits[0]) - 8) if right_hits.size > 0 else ww

    if inner_right - inner_left < ww * 0.4 or inner_bot - inner_top < wh * 0.4:
        return None

    work = ink.copy()
    if inner_top > 0:
        work[:inner_top, :] = False
    if inner_bot < wh:
        work[inner_bot:, :] = False
    if inner_left > 0:
        work[:, :inner_left] = False
    if inner_right < ww:
        work[:, inner_right:] = False

    ih = inner_bot - inner_top
    iw = inner_right - inner_left
    content_top = inner_top

    # 2. Mask top revision strip (top 14%, density >= 0.68)
    inner_view = work[inner_top:inner_bot, inner_left:inner_right]
    row_d9_inner = _sliding_band_row_density(inner_view, band=9)
    rev_lim = max(1, int(ih * 0.14))
    rev_hits = np.where(row_d9_inner[:rev_lim] >= 0.68)[0]
    if rev_hits.size > 0:
        rev_cut_y = inner_top + int(rev_hits[-1]) + 6
        work[:rev_cut_y, :] = False
        content_top = max(content_top, rev_cut_y)

    # 3. Mask bottom title block (bottom 32%): check BOTH full-width (>= 0.72) AND right-side (>= 0.65)
    # Require >= 2 distinct horizontal rule bands so a single part outline never triggers false clipping.
    tb_rel_start = int(ih * 0.68)
    tb_start = inner_top + tb_rel_start
    tb_full_ceiling: Optional[int] = None
    tb_right_ceiling: Optional[int] = None
    tb_right_x0: Optional[int] = None

    full_tb_hits = np.where(row_d9_inner[tb_rel_start:] >= 0.72)[0]
    if _count_contiguous_runs(full_tb_hits, min_gap=6) >= 2:
        tb_full_ceiling = max(content_top, tb_start + int(full_tb_hits[0]) - 6)
        work[tb_full_ceiling:, :] = False

    rx_half = inner_left + int(iw * 0.50)
    right_d11 = _sliding_band_row_density(work[tb_start:inner_bot, rx_half:inner_right], band=11)
    r_hits = np.where(right_d11 >= 0.65)[0]
    if _count_contiguous_runs(r_hits, min_gap=6) >= 2:
        first_r = int(r_hits[0])
        y_rule = tb_start + first_r
        tb_right_ceiling = max(content_top, y_rule - 6)
        # Trace the top border rule of the right-side title block leftward to find its exact left edge
        band_slice = work[max(inner_top, y_rule - 6) : min(inner_bot, y_rule + 7), :].any(axis=0)
        x_cur = rx_half
        traced_left = rx_half
        gap = 0
        min_left_x = inner_left + int(iw * 0.20)
        while x_cur >= min_left_x:
            if band_slice[x_cur]:
                traced_left = x_cur
                gap = 0
            else:
                gap += 1
                if gap > 10:
                    break
            x_cur -= 1
        tb_right_x0 = max(inner_left, traced_left - max(18, int(iw * 0.02)))
        work[tb_right_ceiling:, tb_right_x0:] = False

    # 4. Mask top-left process table (top 36%, left 50%, >= 4 distinct horizontal rules)
    tl_y1 = inner_top + int(ih * 0.36)
    tl_x1 = inner_left + int(iw * 0.50)
    if tl_y1 > content_top + 16 and tl_x1 > inner_left + 16:
        tl_slice = work[content_top:tl_y1, inner_left:tl_x1]
        # Require at least 4 distinct horizontal table lines spanning >= 55% of left-half width
        tl_row_d = _sliding_band_row_density(tl_slice, band=5)
        tl_rule_rows = np.where(tl_row_d >= 0.55)[0]
        if _count_contiguous_runs(tl_rule_rows, min_gap=3) >= 4:
            table_bot = min(tl_y1, content_top + int(tl_rule_rows[-1]) + 8)
            table_cols = np.where(work[content_top:table_bot, inner_left:tl_x1].any(axis=0))[0]
            if table_cols.size > 0:
                table_right = min(tl_x1, inner_left + int(table_cols[-1]) + 8)
                work[content_top:table_bot, inner_left:table_right] = False

    # 5. Despeckle (keep pixels with >= 3 active pixels in 3x3 neighborhood)
    u = work.astype(np.uint8)
    pad = np.pad(u, 1, mode="constant", constant_values=0)
    nbr = (
        pad[:-2, :-2] + pad[:-2, 1:-1] + pad[:-2, 2:]
        + pad[1:-1, :-2] + pad[1:-1, 1:-1] + pad[1:-1, 2:]
        + pad[2:, :-2] + pad[2:, 1:-1] + pad[2:, 2:]
    )
    clean = work & (nbr >= 3)
    if int(clean.sum()) < 25:
        return None

    # 6. Coarse grid clustering with 4-cell dilation so dimensions stay attached to views
    cell = max(8, int(round(max(ww, wh) / 96.0)))
    gh = (wh + cell - 1) // cell
    gw = (ww + cell - 1) // cell
    pad_h = gh * cell - wh
    pad_w = gw * cell - ww
    padded_clean = np.pad(clean, ((0, pad_h), (0, pad_w)), mode="constant", constant_values=False)
    cell_ink = padded_clean.reshape(gh, cell, gw, cell).sum(axis=(1, 3))
    active = cell_ink >= 2
    if not bool(active.any()):
        return None

    dilated = _dilate_bool_grid(active, radius=4)
    visited = np.zeros((gh, gw), dtype=bool)
    components: List[Tuple[int, List[Tuple[int, int]]]] = []

    for gy in range(gh):
        for gx in range(gw):
            if not dilated[gy, gx] or visited[gy, gx]:
                continue
            q = deque([(gy, gx)])
            visited[gy, gx] = True
            cells_in_comp: List[Tuple[int, int]] = []
            comp_ink = 0
            while q:
                cy, cx = q.popleft()
                if active[cy, cx]:
                    cells_in_comp.append((cy, cx))
                    comp_ink += int(cell_ink[cy, cx])
                for dy in (-1, 0, 1):
                    ny = cy + dy
                    if ny < 0 or ny >= gh:
                        continue
                    for dx in (-1, 0, 1):
                        if dy == 0 and dx == 0:
                            continue
                        nx = cx + dx
                        if 0 <= nx < gw and dilated[ny, nx] and not visited[ny, nx]:
                            visited[ny, nx] = True
                            q.append((ny, nx))
            if comp_ink > 0 and cells_in_comp:
                components.append((comp_ink, cells_in_comp))

    if not components:
        return None

    components.sort(key=lambda item: item[0], reverse=True)
    main_ink = components[0][0]
    kept_grid = np.zeros((gh, gw), dtype=bool)
    for comp_ink, comp_cells in components:
        if comp_ink >= main_ink * 0.14:
            for cy, cx in comp_cells:
                kept_grid[cy, cx] = True

    # 7. Exact ink bbox within kept cells + generous 7% padding clamped to safe inner bounds
    kept_px_mask = np.repeat(np.repeat(kept_grid, cell, axis=0), cell, axis=1)[:wh, :ww] & clean
    ys, xs = np.where(kept_px_mask)
    if ys.size == 0 or xs.size == 0:
        return None

    x0 = int(xs.min())
    y0 = int(ys.min())
    x1 = int(xs.max()) + 1
    y1 = int(ys.max()) + 1

    bw = x1 - x0
    bh = y1 - y0
    pad_x = max(12, int(round(bw * 0.07)))
    pad_y = max(12, int(round(bh * 0.07)))

    max_y_clamp = inner_bot
    if tb_full_ceiling is not None:
        max_y_clamp = min(max_y_clamp, tb_full_ceiling)
    if tb_right_ceiling is not None and tb_right_x0 is not None:
        if x1 > tb_right_x0 and y1 <= tb_right_ceiling + 4:
            max_y_clamp = min(max_y_clamp, tb_right_ceiling)

    x0 = max(inner_left, x0 - pad_x)
    y0 = max(content_top, y0 - pad_y)
    x1 = min(inner_right, x1 + pad_x)
    y1 = min(max_y_clamp, y1 + pad_y)

    # 8. Map back to original image coordinates & fail-safe validity check
    ox0 = max(0, int(math.floor(x0 / scale)))
    oy0 = max(0, int(math.floor(y0 / scale)))
    ox1 = min(orig_w, int(math.ceil(x1 / scale)))
    oy1 = min(orig_h, int(math.ceil(y1 / scale)))

    crop_w = ox1 - ox0
    crop_h = oy1 - oy0
    area_ratio = (crop_w * crop_h) / float(orig_w * orig_h)
    if (
        crop_w < orig_w * 0.12
        or crop_h < orig_h * 0.08
        or area_ratio < 0.03
        or area_ratio > 0.80
    ):
        return None
    return (ox0, oy0, ox1, oy1)


def save_part_region_crop(
    image_path: str,
    dst_path: str,
    rotation_cw_deg: int = 0,
    max_side: int = 2800,
) -> Optional[str]:
    """Auto-detect and save a zoomed PNG crop of the part views (stripping frame & title block).

    Returns `dst_path` on success, or `None` when no tighter crop is safely detected.
    """
    img = load_oriented_pil_image(image_path, rotation_cw_deg=rotation_cw_deg, max_side=None)
    bbox = detect_part_region_bbox(img)
    if bbox is None:
        return None
    crop = img.crop(bbox)
    if max_side and max_side > 0 and max(crop.width, crop.height) > max_side:
        scale = max_side / float(max(crop.width, crop.height))
        new_w = max(1, int(round(crop.width * scale)))
        new_h = max(1, int(round(crop.height * scale)))
        crop = crop.resize((new_w, new_h), Image.Resampling.LANCZOS)
    Path(dst_path).parent.mkdir(parents=True, exist_ok=True)
    crop.save(dst_path, format="PNG", optimize=True)
    return dst_path


def _load_sheet_label_font(size: int = 20) -> ImageFont.ImageFont:
    """Load an installed sans-serif TTF font for ASCII panel header labels, falling back safely."""
    fonts_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    candidates = [
        fonts_dir / "segoeuib.ttf",
        fonts_dir / "segoeui.ttf",
        fonts_dir / "arialbd.ttf",
        fonts_dir / "arial.ttf",
        fonts_dir / "DejaVuSans.ttf",
        Path("DejaVuSans.ttf"),
    ]
    for cand in candidates:
        try:
            if cand.is_file() or not cand.is_absolute():
                return ImageFont.truetype(str(cand), size)
        except OSError:
            continue
    return ImageFont.load_default()


def _load_cjk_label_font(size: int = 20) -> Tuple[ImageFont.ImageFont, bool]:
    """Load a CJK-capable TTF/TTC font when available; returns (font, supports_cjk)."""
    fonts_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    cjk_candidates = [
        fonts_dir / "msyhbd.ttc",
        fonts_dir / "msyh.ttc",
        fonts_dir / "simhei.ttf",
        fonts_dir / "Dengb.ttf",
        fonts_dir / "Deng.ttf",
        fonts_dir / "simsun.ttc",
    ]
    for cand in cjk_candidates:
        try:
            if cand.is_file():
                return ImageFont.truetype(str(cand), size), True
        except OSError:
            continue
    return _load_sheet_label_font(size), False


def _render_dual_3d_canvas(
    front_3d_path: str,
    back_3d_path: str,
    *,
    cell_w: int = 1280,
    cell_h: int = 920,
) -> Image.Image:
    """Build an in-memory side-by-side dual-angle 3D preview canvas."""
    has_front = bool(front_3d_path and os.path.isfile(front_3d_path))
    has_back = bool(back_3d_path and os.path.isfile(back_3d_path))
    if has_front and has_back:
        if os.path.normcase(os.path.abspath(front_3d_path)) == os.path.normcase(
            os.path.abspath(back_3d_path)
        ):
            has_back = False
    if not has_front and not has_back:
        raise FileNotFoundError("Dual 3D preview requires at least one existing 3D preview image.")

    cw = max(64, int(cell_w))
    ch = max(64, int(cell_h))
    header_h = 36
    pad = 8
    font, has_cjk = _load_cjk_label_font(20)

    panels: List[Tuple[str, Image.Image]] = []
    try:
        if has_front:
            f_im = load_oriented_pil_image(front_3d_path, rotation_cw_deg=0, max_side=None)
            f_label = "3D 主视角" if has_cjk else "3D Front View"
            panels.append((f_label, f_im))
        if has_back:
            b_im = load_oriented_pil_image(back_3d_path, rotation_cw_deg=0, max_side=None)
            b_label = "3D 背面视角" if has_cjk else "3D Back View"
            panels.append((b_label, b_im))

        cols = len(panels)
        slot_h = ch + header_h
        canvas_w = cols * cw + (cols + 1) * pad
        canvas_h = slot_h + 2 * pad
        canvas = Image.new("RGB", (canvas_w, canvas_h), (255, 255, 255))
        draw = ImageDraw.Draw(canvas)

        for idx, (label, panel_im) in enumerate(panels):
            x0 = pad + idx * (cw + pad)
            y0 = pad
            draw.rectangle([x0, y0, x0 + cw - 1, y0 + header_h - 1], fill=(35, 45, 60))
            tb = draw.textbbox((0, 0), label, font=font)
            th = max(1, tb[3] - tb[1])
            ty = y0 + max(0, (header_h - th) // 2 - tb[1])
            draw.text((x0 + 12, ty), label, fill=(255, 255, 255), font=font)

            scale = min(cw / float(max(1, panel_im.width)), ch / float(max(1, panel_im.height)))
            nw = max(1, int(round(panel_im.width * scale)))
            nh = max(1, int(round(panel_im.height * scale)))
            if (nw, nh) != (panel_im.width, panel_im.height):
                fitted = panel_im.resize((nw, nh), Image.Resampling.LANCZOS)
                try:
                    canvas.paste(fitted, (x0 + (cw - nw) // 2, y0 + header_h + (ch - nh) // 2))
                finally:
                    fitted.close()
            else:
                canvas.paste(panel_im, (x0 + (cw - nw) // 2, y0 + header_h + (ch - nh) // 2))

            draw.rectangle(
                [x0, y0 + header_h, x0 + cw - 1, y0 + slot_h - 1],
                outline=(205, 212, 222),
                width=1,
            )
        return canvas
    finally:
        for _label, im in panels:
            try:
                im.close()
            except Exception:
                pass


def compose_dual_3d_preview(
    front_3d_path: str,
    back_3d_path: str,
    dst_path: str,
    *,
    cell_w: int = 1280,
    cell_h: int = 920,
) -> str:
    """Compose a high-res side-by-side [Front | Back] 3D preview PNG atomically.

    Handles missing or identical back images gracefully by rendering a single labeled panel.
    """
    canvas: Optional[Image.Image] = None
    tmp_path: Optional[str] = None
    try:
        canvas = _render_dual_3d_canvas(
            front_3d_path=front_3d_path,
            back_3d_path=back_3d_path,
            cell_w=cell_w,
            cell_h=cell_h,
        )
        dst_p = Path(dst_path)
        dst_p.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=str(dst_p.parent),
            prefix=f".{dst_p.stem}_",
            suffix=".tmp.png",
            delete=False,
        ) as tf:
            tmp_path = tf.name
        canvas.save(tmp_path, format="PNG", optimize=True)
        os.replace(tmp_path, dst_path)
        tmp_path = None
        return dst_path
    finally:
        if canvas is not None:
            try:
                canvas.close()
            except Exception:
                pass
        if tmp_path:
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def compose_qa_comparison_sheet(
    orig_image_path: str,
    orig_rotation_deg: int,
    generated_drw_png_path: str,
    dst_path: str,
    part_crop_path: str = "",
    generated_3d_png_path: str = "",
    generated_3d_back_png_path: str = "",
    cell_w: int = 1280,
    cell_h: int = 920,
) -> str:
    """Compose a labeled 2x2 (or 1x2) visual QA comparison PNG from blueprint and SolidWorks previews."""
    cw = max(64, int(cell_w))
    ch = max(64, int(cell_h))
    header_h = 36
    pad = 8

    panels: List[Tuple[str, Image.Image]] = []
    canvas: Optional[Image.Image] = None
    tmp_path: Optional[str] = None
    try:
        orig_im = load_oriented_pil_image(orig_image_path, rotation_cw_deg=orig_rotation_deg, max_side=None)
        panels.append(("1. Original Full Blueprint", orig_im))

        crop_im: Optional[Image.Image] = None
        if part_crop_path and os.path.isfile(part_crop_path):
            try:
                crop_im = load_oriented_pil_image(part_crop_path, rotation_cw_deg=orig_rotation_deg, max_side=None)
            except Exception as exc:
                logger.debug(
                    "Precomputed part crop load failed in compose_qa_comparison_sheet (%s): %s",
                    part_crop_path,
                    exc,
                )
                crop_im = None
        if crop_im is None:
            try:
                bbox = detect_part_region_bbox(orig_im)
                if bbox is not None:
                    crop_im = orig_im.crop(bbox)
            except Exception as exc:
                logger.debug(
                    "Auto part crop failed in compose_qa_comparison_sheet (%s): %s",
                    orig_image_path,
                    exc,
                )
                crop_im = None
        if crop_im is not None:
            panels.append(("2. Original Part-Entity Zoom", crop_im))

        has_drw = bool(generated_drw_png_path and os.path.isfile(generated_drw_png_path))
        if has_drw:
            drw_im = load_oriented_pil_image(generated_drw_png_path, rotation_cw_deg=0, max_side=None)
            panels.append(("3. SolidWorks Generated GB Drawing", drw_im))

        norm_drw = (
            os.path.normcase(os.path.abspath(generated_drw_png_path))
            if has_drw
            else ""
        )
        has_3d = bool(generated_3d_png_path and os.path.isfile(generated_3d_png_path))
        if has_drw and has_3d and os.path.normcase(os.path.abspath(generated_3d_png_path)) == norm_drw:
            has_3d = False
        has_3d_back = bool(generated_3d_back_png_path and os.path.isfile(generated_3d_back_png_path))
        if has_3d_back:
            norm_back = os.path.normcase(os.path.abspath(generated_3d_back_png_path))
            if has_drw and norm_back == norm_drw:
                has_3d_back = False
            elif has_3d and norm_back == os.path.normcase(os.path.abspath(generated_3d_png_path)):
                has_3d_back = False

        if has_3d and has_3d_back:
            dual_im = _render_dual_3d_canvas(
                generated_3d_png_path,
                generated_3d_back_png_path,
                cell_w=max(64, cw // 2),
                cell_h=max(64, ch),
            )
            panels.append(("4. SolidWorks 3D Dual-Angle (Front | Back)", dual_im))
        elif has_3d:
            p3d_im = load_oriented_pil_image(generated_3d_png_path, rotation_cw_deg=0, max_side=None)
            panels.append(("4. SolidWorks 3D Model Preview", p3d_im))
        elif has_3d_back:
            p3d_back_im = load_oriented_pil_image(generated_3d_back_png_path, rotation_cw_deg=0, max_side=None)
            panels.append(("4. SolidWorks 3D Model Preview (Back)", p3d_back_im))

        cols = 2 if len(panels) >= 2 else 1
        rows = 2 if len(panels) >= 3 else 1
        slot_h = ch + header_h
        canvas_w = cols * cw + (cols + 1) * pad
        canvas_h = rows * slot_h + (rows + 1) * pad

        canvas = Image.new("RGB", (canvas_w, canvas_h), (255, 255, 255))
        draw = ImageDraw.Draw(canvas)
        font = _load_sheet_label_font(20)

        for idx, (label, panel_im) in enumerate(panels):
            r, c = divmod(idx, cols)
            x0 = pad + c * (cw + pad)
            y0 = pad + r * (slot_h + pad)

            draw.rectangle([x0, y0, x0 + cw - 1, y0 + header_h - 1], fill=(35, 45, 60))
            tb = draw.textbbox((0, 0), label, font=font)
            th = max(1, tb[3] - tb[1])
            ty = y0 + max(0, (header_h - th) // 2 - tb[1])
            draw.text((x0 + 12, ty), label, fill=(255, 255, 255), font=font)

            scale = min(cw / float(max(1, panel_im.width)), ch / float(max(1, panel_im.height)))
            nw = max(1, int(round(panel_im.width * scale)))
            nh = max(1, int(round(panel_im.height * scale)))
            if (nw, nh) != (panel_im.width, panel_im.height):
                fitted = panel_im.resize((nw, nh), Image.Resampling.LANCZOS)
                try:
                    canvas.paste(fitted, (x0 + (cw - nw) // 2, y0 + header_h + (ch - nh) // 2))
                finally:
                    fitted.close()
            else:
                canvas.paste(panel_im, (x0 + (cw - nw) // 2, y0 + header_h + (ch - nh) // 2))

            draw.rectangle(
                [x0, y0 + header_h, x0 + cw - 1, y0 + slot_h - 1],
                outline=(205, 212, 222),
                width=1,
            )

        dst_p = Path(dst_path)
        dst_p.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=str(dst_p.parent),
            prefix=f".{dst_p.stem}_",
            suffix=".tmp.png",
            delete=False,
        ) as tf:
            tmp_path = tf.name
        canvas.save(tmp_path, format="PNG", optimize=True)
        os.replace(tmp_path, dst_path)
        tmp_path = None
        return dst_path
    finally:
        if canvas is not None:
            try:
                canvas.close()
            except Exception:
                pass
        for _label, im in panels:
            try:
                im.close()
            except Exception:
                pass
        if tmp_path:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
