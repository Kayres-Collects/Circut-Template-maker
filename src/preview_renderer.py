"""Fast screen-resolution live sheet preview renderer with hit-testing and DFC badges."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional, Sequence

from PIL import Image, ImageDraw, ImageFont

from .card_processor import (
    apply_bleed_trim,
    compute_back_placement,
    compute_front_rotation_ccw,
    load_upright_rgb,
    will_card_be_trimmed,
)
from .config import AppConfig
from .models import CardItem, DetectedSlot
from .svg_generator import compute_svg_layout_mm
from .template_detector import LoadedTemplate

PreviewSide = Literal["front", "back"]
MM_PER_INCH = 25.4
SYNTHETIC_PAGE_W = 5100
SYNTHETIC_PAGE_H = 6600
SYNTHETIC_DPI = 600


@dataclass(frozen=True)
class PreviewHitbox:
    """Clickable rectangle on the rendered preview image."""

    slot_index: int  # 0..6 within current sheet
    x0: int
    y0: int
    x1: int
    y1: int


@dataclass
class RenderedPreview:
    """Rendered preview image + clickable hitboxes for each of the 7 slots."""

    image: Image.Image
    hitboxes: list[PreviewHitbox]


class ThumbnailCache:
    """Lightweight in-memory cache of upright RGB images to keep live preview snappy."""

    def __init__(self, max_entries: int = 250) -> None:
        self._cache: dict[tuple[str, int, int], Image.Image] = {}
        self._max_entries = max_entries

    def get_upright(self, path: str, max_side: int = 512) -> Optional[Image.Image]:
        key = (path, max_side, 0)
        if key in self._cache:
            return self._cache[key]
        if not path or not Path(path).is_file():
            return None
        try:
            img = load_upright_rgb(path)
            img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            if len(self._cache) >= self._max_entries:
                # Evict oldest entry
                self._cache.pop(next(iter(self._cache)))
            self._cache[key] = img
            return img
        except Exception:
            return None

    def clear(self) -> None:
        self._cache.clear()


def build_synthetic_slots(config: AppConfig) -> list[DetectedSlot]:
    """Generate approximate 600 DPI US Letter T-shape slots when no template PDF is loaded yet."""
    total_w_mm, total_h_mm, rects_mm = compute_svg_layout_mm(
        card_width_mm=config.card_width_mm,
        card_height_mm=config.card_height_mm,
        gap_mm=config.card_gap_mm,
    )
    px_per_mm = SYNTHETIC_DPI / MM_PER_INCH
    offset_x_px = (SYNTHETIC_PAGE_W - total_w_mm * px_per_mm) / 2.0
    offset_y_px = (SYNTHETIC_PAGE_H - total_h_mm * px_per_mm) / 2.0

    slots: list[DetectedSlot] = []
    for idx, (_rid, x_mm, y_mm, w_mm, h_mm) in enumerate(rects_mm):
        slots.append(
            DetectedSlot(
                index=idx,
                x=int(round(offset_x_px + x_mm * px_per_mm)),
                y=int(round(offset_y_px + y_mm * px_per_mm)),
                w=int(round(w_mm * px_per_mm)),
                h=int(round(h_mm * px_per_mm)),
            )
        )
    return slots


def _load_font(size: int) -> ImageFont.ImageFont:
    for name in ("segoeui.ttf", "arial.ttf", "DejaVuSans-Bold.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    return ImageFont.load_default()


def render_sheet_preview(
    template: Optional[LoadedTemplate],
    sheet_cards: Sequence[Optional[CardItem]],
    config: AppConfig,
    side: PreviewSide = "front",
    selected_slot_index: Optional[int] = None,
    preview_height: int = 760,
    thumb_cache: Optional[ThumbnailCache] = None,
) -> RenderedPreview:
    """Render a fast interactive preview of a 7-card sheet (Front or Back view)."""
    cache = thumb_cache or ThumbnailCache()

    if template is not None:
        page_w = template.page_width
        page_h = template.page_height
        dpi = template.dpi
        slots = template.slots
    else:
        page_w = SYNTHETIC_PAGE_W
        page_h = SYNTHETIC_PAGE_H
        dpi = SYNTHETIC_DPI
        slots = build_synthetic_slots(config)

    scale = preview_height / float(page_h)
    pw = max(1, int(round(page_w * scale)))
    ph = preview_height

    if side == "front" and template is not None:
        canvas = template.get_preview_overlay(max_height=ph).copy()
        pw, ph = canvas.size
        scale = ph / float(page_h)
    else:
        canvas = Image.new("RGB", (pw, ph), (255, 255, 255))

    draw = ImageDraw.Draw(canvas)

    # Subtle page border
    draw.rectangle([0, 0, pw - 1, ph - 1], outline=(180, 185, 195), width=1)

    if side == "front" and template is None:
        # Draw subtle placeholder corner marks so user knows template isn't loaded yet
        m = int(round(pw * 0.045))
        arm = int(round(pw * 0.06))
        col = (210, 215, 225)
        for cx, cy, dx, dy in [
            (m, m, arm, arm),
            (pw - m, m, -arm, arm),
            (m, ph - m, arm, -arm),
            (pw - m, ph - m, -arm, -arm),
        ]:
            draw.line([(cx, cy), (cx + dx, cy)], fill=col, width=2)
            draw.line([(cx, cy), (cx, cy + dy)], fill=col, width=2)

    hitboxes: list[PreviewHitbox] = []
    badge_font = _load_font(max(10, int(round(ph * 0.015))))
    slot_font = _load_font(max(10, int(round(ph * 0.014))))

    expand_mm = max(0.0, float(config.back_bleed_expand_mm)) if side == "back" else 0.0
    expand_px_preview = int(round((expand_mm / MM_PER_INCH) * dpi * scale))

    # Prepare back-pass data if needed
    slot_rects_preview: list[tuple[int, int, int, int, int, int, Optional[Image.Image]]] = []

    for slot, card in zip(slots, sheet_cards):
        if side == "front":
            rx = int(round(slot.x * scale))
            ry = int(round(slot.y * scale))
            rw = max(1, int(round(slot.w * scale)))
            rh = max(1, int(round(slot.h * scale)))
            rot = compute_front_rotation_ccw(slot)
            img_path = card.image_path if (card and not card.is_empty) else None
        else:
            bp = compute_back_placement(
                slot=slot,
                page_w=page_w,
                page_h=page_h,
                flip_mode=config.flip_mode,
                nudge_x_mm=config.back_x_offset_mm,
                nudge_y_mm=config.back_y_offset_mm,
                dpi=dpi,
            )
            rx = int(round(bp.x * scale))
            ry = int(round(bp.y * scale))
            rw = max(1, int(round(bp.w * scale)))
            rh = max(1, int(round(bp.h * scale)))
            rot = bp.rotation_ccw
            if card and not card.is_empty:
                if card.custom_back_path and Path(card.custom_back_path).is_file():
                    img_path = card.custom_back_path
                elif config.default_back_path and Path(config.default_back_path).is_file():
                    img_path = config.default_back_path
                else:
                    img_path = None
            else:
                img_path = None

        hitboxes.append(PreviewHitbox(slot_index=slot.index, x0=rx, y0=ry, x1=rx + rw, y1=ry + rh))

        rendered_card: Optional[Image.Image] = None
        if img_path:
            base = cache.get_upright(img_path, max_side=max(rw, rh) * 2 + 64)
            if base is not None:
                bmode = card.bleed_mode if (card and (side == "front" or card.is_dfc)) else "auto"
                trimmed_img, _ = apply_bleed_trim(
                    base,
                    bleed_mode=bmode,
                    global_auto_trim=config.auto_trim_bleed,
                    manual_trim_mm=config.manual_trim_mm,
                )
                if rot % 360 != 0:
                    trimmed_img = trimmed_img.rotate(rot % 360, expand=True)
                target_w = rw + 2 * expand_px_preview
                target_h = rh + 2 * expand_px_preview
                rendered_card = trimmed_img.resize(
                    (max(1, target_w), max(1, target_h)), Image.Resampling.LANCZOS
                )

        slot_rects_preview.append((slot.index, rx, ry, rw, rh, expand_px_preview, rendered_card))

    # Pass 1: Paste expanded bleed on back view
    if side == "back" and expand_px_preview > 0:
        for _idx, rx, ry, _rw, _rh, exp, rendered_card in slot_rects_preview:
            if rendered_card is not None:
                canvas.paste(rendered_card, (rx - exp, ry - exp))

    # Pass 2: Paste exact card cut regions (and empty slot placeholders)
    for idx, rx, ry, rw, rh, exp, rendered_card in slot_rects_preview:
        card = sheet_cards[idx] if idx < len(sheet_cards) else None
        if rendered_card is not None:
            if exp > 0:
                inner = rendered_card.crop((exp, exp, exp + rw, exp + rh))
                canvas.paste(inner, (rx, ry))
            else:
                canvas.paste(rendered_card, (rx, ry))
        else:
            fill_col = (242, 245, 250) if (card is None or card.is_empty) else (255, 244, 232)
            draw.rectangle([rx, ry, rx + rw, ry + rh], fill=fill_col, outline=(190, 198, 210), width=1)
            msg = f"Slot {idx + 1}\n(Empty)" if (card is None or card.is_empty) else f"Slot {idx + 1}\nNo Back Set"
            draw.multiline_text(
                (rx + rw // 2, ry + rh // 2),
                msg,
                fill=(120, 130, 145),
                font=slot_font,
                anchor="mm",
                align="center",
            )

        # Draw cut-box outline & selection highlight
        is_selected = selected_slot_index == idx
        if is_selected:
            draw.rectangle([rx - 2, ry - 2, rx + rw + 2, ry + rh + 2], outline=(0, 180, 255), width=3)
        else:
            outline_col = (140, 150, 165) if side == "front" else (180, 188, 200)
            draw.rectangle([rx, ry, rx + rw, ry + rh], outline=outline_col, width=1)

        # Slot number pill (top-left of box)
        pill_text = str(idx + 1)
        draw.rounded_rectangle([rx + 4, ry + 4, rx + 22, ry + 22], radius=4, fill=(24, 28, 36))
        draw.text((rx + 13, ry + 13), pill_text, fill=(255, 255, 255), font=slot_font, anchor="mm")

        # DFC badge for double-sided cards
        if card and not card.is_empty and card.is_dfc:
            bx1 = rx + rw - 4
            bx0 = max(rx + 26, bx1 - 36)
            draw.rounded_rectangle([bx0, ry + 4, bx1, ry + 22], radius=4, fill=(217, 70, 239))
            draw.text(
                ((bx0 + bx1) // 2, ry + 13),
                "DFC",
                fill=(255, 255, 255),
                font=badge_font,
                anchor="mm",
            )

        # Auto-trim indicator badge (bottom-right)
        if card and not card.is_empty:
            target_path = card.image_path if side == "front" else card.custom_back_path
            if target_path and will_card_be_trimmed(
                target_path,
                card.bleed_mode,
                config.auto_trim_bleed,
                config.manual_trim_mm,
            ):
                tx1 = rx + rw - 4
                tx0 = max(rx + 4, tx1 - 38)
                ty1 = ry + rh - 4
                ty0 = ty1 - 17
                draw.rounded_rectangle([tx0, ty0, tx1, ty1], radius=3, fill=(16, 145, 110))
                draw.text(
                    ((tx0 + tx1) // 2, (ty0 + ty1) // 2),
                    "TRIM",
                    fill=(255, 255, 255),
                    font=badge_font,
                    anchor="mm",
                )

    return RenderedPreview(image=canvas, hitboxes=hitboxes)
