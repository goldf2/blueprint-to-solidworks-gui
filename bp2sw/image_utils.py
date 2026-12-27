"""Image loading, rotation, thumbnail, and base64 encoding helpers."""

from __future__ import annotations

import base64
import io
from pathlib import Path
from typing import Optional, Tuple

from PIL import Image, ImageOps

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
    img = load_oriented_pil_image(image_path, rotation_cw_deg)
    w, h = img.size
    if max(w, h) > max_side:
        scale = max_side / float(max(w, h))
        img = img.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)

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
