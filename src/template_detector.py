"""Feature 2: Automatic 600 DPI Cricut Template PDF Detection & Overlay Extraction."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import cv2
import fitz  # PyMuPDF
import numpy as np
from PIL import Image

from .models import DetectedSlot

TARGET_DPI = 600
PDF_BASE_DPI = 72.0


class TemplateDetectionError(RuntimeError):
    """Raised when the Cricut template PDF cannot be parsed into 7 card slots."""


@dataclass
class LoadedTemplate:
    """Parsed 600 DPI Cricut template with 7 sorted slots and marks-only overlay."""

    pdf_path: Path
    page_width: int
    page_height: int
    dpi: int
    slots: list[DetectedSlot]  # Strictly 7 slots in reading order
    marks_overlay: Image.Image  # 600 DPI RGB image with 7 card boxes whitened out
    _preview_overlay_cache: Optional[Image.Image] = None

    def get_preview_overlay(self, max_height: int = 900) -> Image.Image:
        """Return a cached downscaled copy of the registration-marks overlay for fast UI previews."""
        if (
            self._preview_overlay_cache is not None
            and self._preview_overlay_cache.height == max_height
        ):
            return self._preview_overlay_cache
        scale = max_height / float(self.page_height)
        pw = max(1, int(round(self.page_width * scale)))
        self._preview_overlay_cache = self.marks_overlay.resize(
            (pw, max_height), Image.Resampling.LANCZOS
        )
        return self._preview_overlay_cache


def render_pdf_page_rgb(pdf_path: Path | str, dpi: int = TARGET_DPI, page_index: int = 0) -> Image.Image:
    """Render a PDF page to an RGB Pillow Image at the requested DPI using PyMuPDF."""
    path = Path(pdf_path)
    if not path.is_file():
        raise TemplateDetectionError(f"Template PDF not found: {path}")

    with fitz.open(str(path)) as doc:
        if len(doc) <= page_index:
            raise TemplateDetectionError(
                f"Template PDF has {len(doc)} page(s); cannot open page {page_index + 1}."
            )
        page = doc[page_index]
        zoom = dpi / PDF_BASE_DPI
        matrix = fitz.Matrix(zoom, zoom)
        pix = page.get_pixmap(matrix=matrix, colorspace=fitz.csRGB, alpha=False)
        return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


def detect_seven_slots(template_rgb: Image.Image) -> list[DetectedSlot]:
    """Detect the 7 solid black card rectangles and ignore the 4 L-shaped corner sensor marks.

    Returns 7 DetectedSlot objects sorted in reading order:
      - Slot 1 (index 0): Top sideways box (w > h)
      - Slots 2-4 (indices 1..3): Middle row upright boxes (h > w), left-to-right
      - Slots 5-7 (indices 4..6): Bottom row upright boxes (h > w), left-to-right
    """
    page_w, page_h = template_rgb.size
    page_area = float(page_w * page_h)

    gray = np.asarray(template_rgb.convert("L"), dtype=np.uint8)
    # Dark pixels (black boxes + black registration marks) become 255
    binary = (gray < 128).astype(np.uint8) * 255

    num_labels, _labels, stats, _centroids = cv2.connectedComponentsWithStats(
        binary, connectivity=8
    )

    candidates: list[tuple[int, int, int, int, int]] = []
    min_area = page_area * 0.015  # ~500k px^2 at 5100x6600; standard card is ~3.06M px^2 (~9.1%)
    max_area = page_area * 0.25

    for label_idx in range(1, num_labels):
        x = int(stats[label_idx, cv2.CC_STAT_LEFT])
        y = int(stats[label_idx, cv2.CC_STAT_TOP])
        w = int(stats[label_idx, cv2.CC_STAT_WIDTH])
        h = int(stats[label_idx, cv2.CC_STAT_HEIGHT])
        area = int(stats[label_idx, cv2.CC_STAT_AREA])

        if w <= 0 or h <= 0:
            continue
        if area < min_area or area > max_area:
            continue

        fill_ratio = area / float(w * h)
        # Solid card boxes have fill_ratio ~ 0.98-1.0; thin L-shaped sensor marks have < 0.35
        if fill_ratio < 0.85:
            continue

        aspect = w / float(h)
        if not (0.45 <= aspect <= 2.2):
            continue

        candidates.append((x, y, w, h, area))

    if len(candidates) > 7:
        # Keep the 7 largest solid rectangular regions
        candidates.sort(key=lambda c: c[4], reverse=True)
        candidates = candidates[:7]

    if len(candidates) != 7:
        raise TemplateDetectionError(
            f"Expected 7 solid black card rectangles, but detected {len(candidates)}. "
            "Make sure you printed the 7-card master SVG from Cricut Design Space without bleed/borders."
        )

    sideways = [c for c in candidates if c[2] > c[3]]
    upright = [c for c in candidates if c[3] >= c[2]]

    if len(sideways) != 1 or len(upright) != 6:
        raise TemplateDetectionError(
            f"Expected 1 top sideways box and 6 upright boxes, but found "
            f"{len(sideways)} sideways and {len(upright)} upright."
        )

    # Sort upright boxes into middle row (3 smallest y) and bottom row (3 largest y)
    upright.sort(key=lambda c: c[1])
    middle_row = sorted(upright[:3], key=lambda c: c[0])
    bottom_row = sorted(upright[3:], key=lambda c: c[0])

    ordered_raw = [sideways[0], *middle_row, *bottom_row]
    return [
        DetectedSlot(index=idx, x=x, y=y, w=w, h=h)
        for idx, (x, y, w, h, _area) in enumerate(ordered_raw)
    ]


def build_marks_only_overlay(
    template_rgb: Image.Image,
    slots: list[DetectedSlot],
    mask_margin_px: int = 3,
) -> Image.Image:
    """Create a 600 DPI registration-marks-only image by whitening the 7 detected card boxes.

    A small margin (default 3 px = ~0.12 mm at 600 DPI) removes any anti-aliased edge
    pixels around the black card rectangles while leaving the 4 corner sensor marks untouched.
    """
    arr = np.array(template_rgb, dtype=np.uint8, copy=True)
    h_img, w_img = arr.shape[:2]

    for slot in slots:
        x0 = max(0, slot.x - mask_margin_px)
        y0 = max(0, slot.y - mask_margin_px)
        x1 = min(w_img, slot.x + slot.w + mask_margin_px)
        y1 = min(h_img, slot.y + slot.h + mask_margin_px)
        arr[y0:y1, x0:x1] = 255

    return Image.fromarray(arr, mode="RGB")


def load_cricut_template(pdf_path: Path | str, dpi: int = TARGET_DPI) -> LoadedTemplate:
    """Render cricut_template.pdf at 600 DPI, detect all 7 slots, and extract the marks overlay."""
    path = Path(pdf_path)
    rendered = render_pdf_page_rgb(path, dpi=dpi, page_index=0)
    slots = detect_seven_slots(rendered)
    overlay = build_marks_only_overlay(rendered, slots, mask_margin_px=3)
    return LoadedTemplate(
        pdf_path=path,
        page_width=rendered.width,
        page_height=rendered.height,
        dpi=dpi,
        slots=slots,
        marks_overlay=overlay,
    )
