"""Fast screen-resolution live sheet preview renderer with multi-level caching, hit-testing, and badges."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional, Sequence

from PIL import Image, ImageDraw, ImageFont

from .card_processor import (
    add_edge_bleed_pad,
    apply_bleed_trim,
    compute_back_placement,
    compute_front_rotation_ccw,
    load_upright_rgb,
    will_card_be_trimmed,
)
from .config import AppConfig
from .models import BleedMode, CardItem, DetectedSlot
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
    """Two-level in-memory image cache so live previews and card reordering feel instantaneous."""

    def __init__(self, max_upright: int = 300, max_rendered: int = 400) -> None:
        self._upright_cache: dict[tuple[str, int], Image.Image] = {}
        self._rendered_cache: dict[tuple[str, int, int, int, str, bool, float], Image.Image] = {}
        self._max_upright = max_upright
        self._max_rendered = max_rendered

    def get_upright(self, path: str, max_side: int = 400) -> Optional[Image.Image]:
        key = (path, max_side)
        cached = self._upright_cache.get(key)
        if cached is not None:
            return cached
        if not path or not Path(path).is_file():
            return None
        try:
            img = load_upright_rgb(path)
            img.thumbnail((max_side, max_side), Image.Resampling.BILINEAR)
            if len(self._upright_cache) >= self._max_upright:
                self._upright_cache.pop(next(iter(self._upright_cache)))
            self._upright_cache[key] = img
            return img
        except Exception:
            return None

    def get_rendered_card(
        self,
        path: str,
        target_w: int,
        target_h: int,
        rotation_ccw: int,
        bleed_mode: BleedMode,
        global_auto_trim: bool,
        manual_trim_mm: float,
    ) -> Optional[Image.Image]:
        """Return a cached trimmed, rotated, and preview-sized card image."""
        rot = rotation_ccw % 360
        key = (path, target_w, target_h, rot, bleed_mode, global_auto_trim, round(manual_trim_mm, 3))
        cached = self._rendered_cache.get(key)
        if cached is not None:
            return cached

        base = self.get_upright(path, max_side=max(360, max(target_w, target_h) + 64))
        if base is None:
            return None

        trimmed, _ = apply_bleed_trim(
            base,
            bleed_mode=bleed_mode,
            global_auto_trim=global_auto_trim,
            manual_trim_mm=manual_trim_mm,
        )
        if rot != 0:
            trimmed = trimmed.rotate(rot, expand=True)
        resized = trimmed.resize((max(1, target_w), max(1, target_h)), Image.Resampling.BILINEAR)

        if len(self._rendered_cache) >= self._max_rendered:
            self._rendered_cache.pop(next(iter(self._rendered_cache)))
        self._rendered_cache[key] = resized
        return resized

    def clear(self) -> None:
        self._upright_cache.clear()
        self._rendered_cache.clear()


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


_FONT_CACHE: dict[int, ImageFont.ImageFont] = {}


def _load_font(size: int) -> ImageFont.ImageFont:
    cached = _FONT_CACHE.get(size)
    if cached is not None:
        return cached
    for name in ("segoeui.ttf", "arial.ttf", "DejaVuSans-Bold.ttf", "DejaVuSans.ttf"):
        try:
            f = ImageFont.truetype(name, size)
            _FONT_CACHE[size] = f
            return f
        except Exception:
            continue
    f = ImageFont.load_default()
    _FONT_CACHE[size] = f
    return f


def render_sheet_preview(
    template: Optional[LoadedTemplate],
    sheet_cards: Sequence[Optional[CardItem]],
    config: AppConfig,
    side: PreviewSide = "front",
    selected_slot_index: Optional[int] = None,
    preview_height: int = 760,
    thumb_cache: Optional[ThumbnailCache] = None,
    is_foil: bool = False,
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

    # Page border (gold highlight if marked as FOIL sheet)
    if is_foil:
        draw.rectangle([1, 1, pw - 2, ph - 2], outline=(234, 179, 8), width=4)
    else:
        draw.rectangle([0, 0, pw - 1, ph - 1], outline=(180, 185, 195), width=1)

    if side == "front" and template is None:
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

    expand_mm = (
        max(0.0, float(config.back_bleed_expand_mm))
        if (side == "back" and config.back_bleed_enabled)
        else 0.0
    )
    expand_px_preview = int(round((expand_mm / MM_PER_INCH) * dpi * scale))
    use_edge_extend = side == "back" and expand_px_preview > 0 and config.back_bleed_mode == "extend"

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
            bmode: BleedMode = card.bleed_mode if (card and (side == "front" or card.is_dfc)) else "auto"
            render_w = rw if use_edge_extend else (rw + 2 * expand_px_preview)
            render_h = rh if use_edge_extend else (rh + 2 * expand_px_preview)
            rendered_card = cache.get_rendered_card(
                path=img_path,
                target_w=render_w,
                target_h=render_h,
                rotation_ccw=rot,
                bleed_mode=bmode,
                global_auto_trim=config.auto_trim_bleed,
                manual_trim_mm=config.manual_trim_mm,
            )
            if rendered_card is not None and use_edge_extend:
                rendered_card = add_edge_bleed_pad(rendered_card, expand_px_preview)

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

        # Cut-box outline (optional selection highlight if caller wants it baked in)
        is_selected = selected_slot_index == idx
        if is_selected:
            draw.rectangle([rx - 2, ry - 2, rx + rw + 2, ry + rh + 2], outline=(0, 180, 255), width=3)
        else:
            outline_col = (217, 165, 20) if is_foil else ((140, 150, 165) if side == "front" else (180, 188, 200))
            draw.rectangle([rx, ry, rx + rw, ry + rh], outline=outline_col, width=1)

        # Slot number pill
        draw.rounded_rectangle([rx + 4, ry + 4, rx + 22, ry + 22], radius=4, fill=(24, 28, 36))
        draw.text((rx + 13, ry + 13), str(idx + 1), fill=(255, 255, 255), font=slot_font, anchor="mm")

        # DFC badge
        if card and not card.is_empty and card.is_dfc:
            bx1 = rx + rw - 4
            bx0 = max(rx + 26, bx1 - 36)
            draw.rounded_rectangle([bx0, ry + 4, bx1, ry + 22], radius=4, fill=(217, 70, 239))
            draw.text(((bx0 + bx1) // 2, ry + 13), "DFC", fill=(255, 255, 255), font=badge_font, anchor="mm")

        # TRIM badge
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
                draw.text(((tx0 + tx1) // 2, (ty0 + ty1) // 2), "TRIM", fill=(255, 255, 255), font=badge_font, anchor="mm")

    # Draw the exact printed 5-point star in the white space on Front View when marked FOIL
    if is_foil and side == "front":
        from .pdf_exporter import draw_foil_star_in_whitespace

        draw_foil_star_in_whitespace(canvas, slots, scale=scale)

    # Preview-only FOIL banner at top center (does not print onto exported PDFs)
    if is_foil:
        banner_w = 136
        bx0 = (pw - banner_w) // 2
        draw.rounded_rectangle([bx0, 6, bx0 + banner_w, 26], radius=6, fill=(202, 138, 4))
        draw.text((pw // 2, 16), "★ FOIL SHEET", fill=(255, 255, 255), font=badge_font, anchor="mm")

    return RenderedPreview(image=canvas, hitboxes=hitboxes)
