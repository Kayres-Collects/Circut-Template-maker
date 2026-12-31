"""Features 4 & 5: Auto-Bleed Trim, Card Preparation, and Smart Back-Page Alignment."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import cv2
import numpy as np
from PIL import Image, ImageOps

from .config import FlipMode
from .models import BleedMode, DetectedSlot

MM_PER_INCH = 25.4
BLEED_ASPECT_THRESHOLD = 0.725
BLEED_CROP_X_RATIO = 0.0435  # 4.35% off left and right
BLEED_CROP_Y_RATIO = 0.0319  # 3.19% off top and bottom
STANDARD_CARD_W_MM = 63.0
STANDARD_CARD_H_MM = 88.0


@dataclass(frozen=True)
class BackPlacement:
    """Computed target rectangle and rotation (degrees CCW) for a back card image."""

    x: int
    y: int
    w: int
    h: int
    rotation_ccw: int  # 0, 90, 180, or 270


_DIM_CACHE: dict[tuple[str, int, int], tuple[int, int]] = {}


def get_upright_dimensions(image_path: Path | str) -> tuple[int, int]:
    """Read an image's upright (EXIF-normalized) dimensions with fast in-memory caching."""
    p = Path(image_path)
    try:
        st = p.stat()
        key = (str(p), st.st_mtime_ns, st.st_size)
        cached = _DIM_CACHE.get(key)
        if cached is not None:
            return cached
    except OSError:
        key = None

    with Image.open(p) as img:
        w, h = img.size
        exif = img.getexif()
        orientation = exif.get(274, 1) if exif else 1
        dims = (h, w) if orientation in (5, 6, 7, 8) else (w, h)

    if key is not None:
        if len(_DIM_CACHE) > 2000:
            _DIM_CACHE.clear()
        _DIM_CACHE[key] = dims
    return dims


def needs_auto_bleed_trim(width: int, height: int) -> bool:
    """Return True if aspect ratio exceeds 0.725 (indicating ~3 mm baked-in MPC bleed)."""
    if height <= 0:
        return False
    return (width / float(height)) > BLEED_ASPECT_THRESHOLD


def will_card_be_trimmed(
    image_path: Optional[str],
    bleed_mode: BleedMode,
    global_auto_trim: bool,
    manual_trim_mm: float = 0.0,
) -> bool:
    """Determine whether a given card image will be bleed-trimmed under current settings."""
    if not image_path or not Path(image_path).is_file():
        return False
    if bleed_mode == "no_trim":
        return False
    if bleed_mode == "force_trim":
        return True
    if manual_trim_mm > 0.0:
        return True
    if not global_auto_trim:
        return False
    try:
        w, h = get_upright_dimensions(image_path)
        return needs_auto_bleed_trim(w, h)
    except Exception:
        return False


def apply_bleed_trim(
    img: Image.Image,
    bleed_mode: BleedMode = "auto",
    global_auto_trim: bool = True,
    manual_trim_mm: float = 0.0,
) -> tuple[Image.Image, bool]:
    """Crop baked-in bleed from an upright card image before resizing.

    Rules:
      - If bleed_mode == "no_trim": never crop.
      - If manual_trim_mm > 0 and bleed_mode != "no_trim": crop proportional to manual_trim_mm
        per side assuming standard card + 2 * manual_trim_mm total size.
      - If bleed_mode == "force_trim" or (global_auto_trim and w / h > 0.725):
        crop 4.35% off left & right and 3.19% off top & bottom.
    """
    if bleed_mode == "no_trim":
        return img, False

    w, h = img.size
    if w <= 4 or h <= 4:
        return img, False

    if manual_trim_mm > 0.0:
        # Proportional crop for manual mm trim per side
        crop_x_ratio = manual_trim_mm / (STANDARD_CARD_W_MM + 2.0 * manual_trim_mm)
        crop_y_ratio = manual_trim_mm / (STANDARD_CARD_H_MM + 2.0 * manual_trim_mm)
        dx = int(round(w * crop_x_ratio))
        dy = int(round(h * crop_y_ratio))
        if dx * 2 < w and dy * 2 < h and (dx > 0 or dy > 0):
            return img.crop((dx, dy, w - dx, h - dy)), True
        return img, False

    should_trim = bleed_mode == "force_trim" or (
        global_auto_trim and needs_auto_bleed_trim(w, h)
    )
    if not should_trim:
        return img, False

    dx = int(round(w * BLEED_CROP_X_RATIO))
    dy = int(round(h * BLEED_CROP_Y_RATIO))
    if dx * 2 < w and dy * 2 < h:
        return img.crop((dx, dy, w - dx, h - dy)), True
    return img, False


def load_upright_rgb(image_path: Path | str) -> Image.Image:
    """Open an image file, normalize EXIF orientation, and convert to RGB (white-flattened if alpha)."""
    with Image.open(image_path) as raw:
        img = ImageOps.exif_transpose(raw)
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[3])
            return bg
        return img.convert("RGB")


def prepare_card_image(
    image_path: Path | str,
    target_w: int,
    target_h: int,
    rotation_ccw: int = 0,
    bleed_mode: BleedMode = "auto",
    global_auto_trim: bool = True,
    manual_trim_mm: float = 0.0,
) -> tuple[Image.Image, bool]:
    """Load upright card art, apply bleed trim, rotate CCW, and resize with LANCZOS."""
    img = load_upright_rgb(image_path)
    img, was_trimmed = apply_bleed_trim(
        img,
        bleed_mode=bleed_mode,
        global_auto_trim=global_auto_trim,
        manual_trim_mm=manual_trim_mm,
    )
    rot = rotation_ccw % 360
    if rot != 0:
        img = img.rotate(rot, expand=True)
    resized = img.resize((max(1, target_w), max(1, target_h)), Image.Resampling.LANCZOS)
    return resized, was_trimmed


def add_edge_bleed_pad(img: Image.Image, pad_px: int) -> Image.Image:
    """Extend the outer edge pixels of an RGB image outward by pad_px on all 4 sides.

    Keeps the card artwork strictly 1:1 inside its cut box while adding a seamless
    bleed border around the outside so printer feed tolerances never expose white paper.
    """
    if pad_px <= 0:
        return img
    arr = np.asarray(img, dtype=np.uint8)
    padded = cv2.copyMakeBorder(
        arr,
        top=pad_px,
        bottom=pad_px,
        left=pad_px,
        right=pad_px,
        borderType=cv2.BORDER_REPLICATE,
    )
    return Image.fromarray(padded, mode="RGB")


def compute_front_rotation_ccw(slot: DetectedSlot) -> int:
    """Front rotation in degrees CCW: 90 CCW for sideways top slot, 0 for upright slots."""
    return 90 if slot.is_sideways else 0


def compute_back_placement(
    slot: DetectedSlot,
    page_w: int,
    page_h: int,
    flip_mode: FlipMode = "short_edge",
    nudge_x_mm: float = 0.0,
    nudge_y_mm: float = 0.0,
    dpi: int = 600,
) -> BackPlacement:
    """Compute exact back-page slot position and CCW rotation for a given front slot.

    Default ("short_edge" / No-Rotate Reload / Top-to-Bottom Flip):
      - Position: (x, page_h - (y + h), w, h)
      - Upright slots (h > w): 180 deg
      - Sideways slot (w > h): 90 deg CCW (same orientation as front)

    Optional ("long_edge" / Book Flip / Left-to-Right Long-Edge Flip):
      - Position: (page_w - (x + w), y, w, h)
      - Upright slots (h > w): 0 deg
      - Sideways slot (w > h): 270 deg CCW (90 deg CW)
    """
    nudge_x_px = int(round((nudge_x_mm / MM_PER_INCH) * dpi))
    nudge_y_px = int(round((nudge_y_mm / MM_PER_INCH) * dpi))

    if flip_mode == "short_edge":
        bx = slot.x + nudge_x_px
        by = page_h - (slot.y + slot.h) + nudge_y_px
        rot = 90 if slot.is_sideways else 180
    elif flip_mode == "long_edge":
        bx = page_w - (slot.x + slot.w) + nudge_x_px
        by = slot.y + nudge_y_px
        rot = 270 if slot.is_sideways else 0
    else:
        raise ValueError(f"Unsupported flip_mode: {flip_mode}")

    return BackPlacement(x=bx, y=by, w=slot.w, h=slot.h, rotation_ccw=rot)
