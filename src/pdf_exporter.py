"""Feature 6 (and Preview Compositing): 600 DPI Sheet Rendering & Lossless US Letter PDF Export."""

from __future__ import annotations

import io
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence

import fitz  # PyMuPDF
from PIL import Image

from .card_processor import (
    BackPlacement,
    compute_back_placement,
    compute_front_rotation_ccw,
    prepare_card_image,
)
from .config import AppConfig
from .models import CardItem
from .template_detector import LoadedTemplate

MM_PER_INCH = 25.4
US_LETTER_W_PT = 612.0  # 8.5 in * 72 pt/in
US_LETTER_H_PT = 792.0  # 11.0 in * 72 pt/in
CARDS_PER_SHEET = 7


@dataclass(frozen=True)
class ExportResult:
    """Summary returned after exporting Fronts & Backs 600 DPI PDFs."""

    fronts_pdf: Path
    backs_pdf: Path
    page_count: int
    total_cards_placed: int
    trimmed_front_count: int
    trimmed_back_count: int
    png_paths: list[Path]
    foil_sheet_numbers: list[int]  # 1-based sheet numbers marked FOIL
    foil_fronts_pdf: Optional[Path] = None
    standard_fronts_pdf: Optional[Path] = None
    foil_summary_txt: Optional[Path] = None


ProgressCallback = Callable[[int, int, str], None]


def chunk_deck_into_sheets(cards: Sequence[CardItem]) -> list[list[Optional[CardItem]]]:
    """Split a flat list of CardItems into 7-slot sheets (padded with None)."""
    if not cards:
        return [[None] * CARDS_PER_SHEET]
    num_sheets = math.ceil(len(cards) / CARDS_PER_SHEET)
    sheets: list[list[Optional[CardItem]]] = []
    for s in range(num_sheets):
        start = s * CARDS_PER_SHEET
        chunk: list[Optional[CardItem]] = list(cards[start : start + CARDS_PER_SHEET])
        while len(chunk) < CARDS_PER_SHEET:
            chunk.append(None)
        sheets.append(chunk)
    return sheets


def compose_front_sheet(
    template: LoadedTemplate,
    sheet_cards: Sequence[Optional[CardItem]],
    config: AppConfig,
) -> tuple[Image.Image, int, int]:
    """Composite one 600 DPI front sheet with Cricut's 4 corner marks preserved.

    Returns (sheet_image, cards_placed, trimmed_count).
    """
    canvas = template.marks_overlay.copy()
    placed = 0
    trimmed = 0

    for slot, card in zip(template.slots, sheet_cards):
        if card is None or card.is_empty or not card.image_path:
            continue
        rot = compute_front_rotation_ccw(slot)
        img, was_trimmed = prepare_card_image(
            image_path=card.image_path,
            target_w=slot.w,
            target_h=slot.h,
            rotation_ccw=rot,
            bleed_mode=card.bleed_mode,
            global_auto_trim=config.auto_trim_bleed,
            manual_trim_mm=config.manual_trim_mm,
        )
        canvas.paste(img, (slot.x, slot.y))
        placed += 1
        if was_trimmed:
            trimmed += 1

    return canvas, placed, trimmed


def compose_back_sheet(
    template: LoadedTemplate,
    sheet_cards: Sequence[Optional[CardItem]],
    config: AppConfig,
) -> tuple[Image.Image, int]:
    """Composite one 600 DPI back sheet with automatic flip alignment, nudge, and bleed expand.

    NO Cricut registration marks are drawn on back pages.
    Uses a 2-pass composite when back_bleed_expand_mm > 0:
      - Pass 1 draws each expanded back image outward by expand_px.
      - Pass 2 draws each card's exact inner (w x h) cut region on top so neighbor bleed
        never overlaps into an adjacent card's cut box.

    Returns (sheet_image, trimmed_custom_backs_count).
    """
    page_w = template.page_width
    page_h = template.page_height
    dpi = template.dpi
    canvas = Image.new("RGB", (page_w, page_h), (255, 255, 255))

    expand_mm = max(0.0, float(config.back_bleed_expand_mm))
    expand_px = int(round((expand_mm / MM_PER_INCH) * dpi))

    default_back = config.default_back_path.strip()
    prepared_entries: list[tuple[BackPlacement, Image.Image, int]] = []
    trimmed_backs = 0

    # Cache prepared default back per (w, h, rot) to avoid redundant LANCZOS work on every slot
    default_back_cache: dict[tuple[int, int, int], Image.Image] = {}

    for slot, card in zip(template.slots, sheet_cards):
        if card is None or card.is_empty:
            continue

        is_custom = bool(card.custom_back_path and Path(card.custom_back_path).is_file())
        back_path = card.custom_back_path if is_custom else default_back
        if not back_path or not Path(back_path).is_file():
            continue

        placement = compute_back_placement(
            slot=slot,
            page_w=page_w,
            page_h=page_h,
            flip_mode=config.flip_mode,
            nudge_x_mm=config.back_x_offset_mm,
            nudge_y_mm=config.back_y_offset_mm,
            dpi=dpi,
        )

        target_w = placement.w + 2 * expand_px
        target_h = placement.h + 2 * expand_px

        if is_custom:
            img, was_trimmed = prepare_card_image(
                image_path=back_path,
                target_w=target_w,
                target_h=target_h,
                rotation_ccw=placement.rotation_ccw,
                bleed_mode=card.bleed_mode,
                global_auto_trim=config.auto_trim_bleed,
                manual_trim_mm=config.manual_trim_mm,
            )
            if was_trimmed:
                trimmed_backs += 1
        else:
            cache_key = (target_w, target_h, placement.rotation_ccw)
            if cache_key not in default_back_cache:
                img, _ = prepare_card_image(
                    image_path=back_path,
                    target_w=target_w,
                    target_h=target_h,
                    rotation_ccw=placement.rotation_ccw,
                    bleed_mode="auto",
                    global_auto_trim=config.auto_trim_bleed,
                    manual_trim_mm=config.manual_trim_mm,
                )
                default_back_cache[cache_key] = img
            img = default_back_cache[cache_key]

        prepared_entries.append((placement, img, expand_px))

    # Pass 1: Paste expanded back images (fills outer bleed + 0.5mm gaps)
    for placement, img, exp in prepared_entries:
        canvas.paste(img, (placement.x - exp, placement.y - exp))

    # Pass 2: Paste exact inner cut region on top so no neighbor's bleed encroaches
    if expand_px > 0:
        for placement, img, exp in prepared_entries:
            inner = img.crop((exp, exp, exp + placement.w, exp + placement.h))
            canvas.paste(inner, (placement.x, placement.y))

    return canvas, trimmed_backs


def _append_lossless_png_stream(doc: fitz.Document, png_bytes: bytes) -> None:
    """Append pre-encoded PNG bytes as a lossless US Letter (8.5 x 11 in) PDF page."""
    page = doc.new_page(width=US_LETTER_W_PT, height=US_LETTER_H_PT)
    page.insert_image(page.rect, stream=png_bytes)


def _encode_png_bytes(image_rgb: Image.Image) -> bytes:
    buf = io.BytesIO()
    image_rgb.save(buf, format="PNG", compress_level=3)
    return buf.getvalue()


def export_deck_pdfs(
    template: LoadedTemplate,
    cards: Sequence[CardItem],
    config: AppConfig,
    output_dir: Path | str,
    progress_cb: Optional[ProgressCallback] = None,
    foil_sheets: Optional[set[int]] = None,
) -> ExportResult:
    """Export lossless 600 DPI fronts_600dpi.pdf and backs_600dpi.pdf (plus optional PNGs & foil splits)."""
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    sheets = chunk_deck_into_sheets(cards)
    num_sheets = len(sheets)
    valid_foil_indices = sorted(i for i in (foil_sheets or set()) if 0 <= i < num_sheets)
    foil_set = set(valid_foil_indices)
    has_foil = len(foil_set) > 0

    total_steps = num_sheets * 2 + 2
    step = 0

    fronts_doc = fitz.open()
    backs_doc = fitz.open()
    foil_fronts_doc = fitz.open() if has_foil else None
    std_fronts_doc = fitz.open() if has_foil else None

    png_paths: list[Path] = []
    total_placed = 0
    total_trimmed_fronts = 0
    total_trimmed_backs = 0
    foil_fronts_pdf: Optional[Path] = None
    standard_fronts_pdf: Optional[Path] = None
    foil_summary_txt: Optional[Path] = None

    try:
        for zero_idx, sheet_cards in enumerate(sheets):
            sheet_num = zero_idx + 1
            is_foil = zero_idx in foil_set
            foil_tag = "_FOIL" if is_foil else ""

            if progress_cb:
                label = " [FOIL]" if is_foil else ""
                progress_cb(step, total_steps, f"Rendering Front Sheet {sheet_num}/{num_sheets}{label} at 600 DPI...")
            front_img, placed, trimmed_f = compose_front_sheet(template, sheet_cards, config)
            total_placed += placed
            total_trimmed_fronts += trimmed_f
            front_png = _encode_png_bytes(front_img)
            _append_lossless_png_stream(fronts_doc, front_png)
            if has_foil:
                if is_foil and foil_fronts_doc is not None:
                    _append_lossless_png_stream(foil_fronts_doc, front_png)
                elif not is_foil and std_fronts_doc is not None:
                    _append_lossless_png_stream(std_fronts_doc, front_png)
            if config.export_pngs:
                p = out_dir / f"front_page_{sheet_num:02d}{foil_tag}_600dpi.png"
                front_img.save(p, format="PNG", dpi=(template.dpi, template.dpi))
                png_paths.append(p)
            step += 1

            if progress_cb:
                progress_cb(step, total_steps, f"Rendering Back Sheet {sheet_num}/{num_sheets} at 600 DPI...")
            back_img, trimmed_b = compose_back_sheet(template, sheet_cards, config)
            total_trimmed_backs += trimmed_b
            back_png = _encode_png_bytes(back_img)
            _append_lossless_png_stream(backs_doc, back_png)
            if config.export_pngs:
                p = out_dir / f"back_page_{sheet_num:02d}{foil_tag}_600dpi.png"
                back_img.save(p, format="PNG", dpi=(template.dpi, template.dpi))
                png_paths.append(p)
            step += 1

        fronts_pdf = out_dir / "fronts_600dpi.pdf"
        backs_pdf = out_dir / "backs_600dpi.pdf"

        if progress_cb:
            progress_cb(step, total_steps, "Saving fronts_600dpi.pdf...")
        fronts_doc.save(str(fronts_pdf), deflate=True)
        step += 1

        if progress_cb:
            progress_cb(step, total_steps, "Saving backs_600dpi.pdf...")
        backs_doc.save(str(backs_pdf), deflate=True)
        step += 1

        if has_foil:
            if foil_fronts_doc is not None and len(foil_fronts_doc) > 0:
                foil_fronts_pdf = out_dir / "fronts_foil_600dpi.pdf"
                foil_fronts_doc.save(str(foil_fronts_pdf), deflate=True)
            if std_fronts_doc is not None and len(std_fronts_doc) > 0:
                standard_fronts_pdf = out_dir / "fronts_standard_600dpi.pdf"
                std_fronts_doc.save(str(standard_fronts_pdf), deflate=True)

            lines = ["FOIL SHEETS SUMMARY", "===================", ""]
            for fi in valid_foil_indices:
                lines.append(f"Sheet {fi + 1} (FOIL):")
                for slot_i, card in enumerate(sheets[fi], start=1):
                    name = card.display_name if (card and not card.is_empty) else "(Empty Slot)"
                    lines.append(f"  Slot {slot_i}: {name}")
                lines.append("")
            foil_summary_txt = out_dir / "foil_sheets_summary.txt"
            foil_summary_txt.write_text("\n".join(lines), encoding="utf-8")

        if progress_cb:
            progress_cb(total_steps, total_steps, "Export complete!")
    finally:
        fronts_doc.close()
        backs_doc.close()
        if foil_fronts_doc is not None:
            foil_fronts_doc.close()
        if std_fronts_doc is not None:
            std_fronts_doc.close()

    return ExportResult(
        fronts_pdf=fronts_pdf,
        backs_pdf=backs_pdf,
        page_count=num_sheets,
        total_cards_placed=total_placed,
        trimmed_front_count=total_trimmed_fronts,
        trimmed_back_count=total_trimmed_backs,
        png_paths=png_paths,
        foil_sheet_numbers=[i + 1 for i in valid_foil_indices],
        foil_fronts_pdf=foil_fronts_pdf,
        standard_fronts_pdf=standard_fronts_pdf,
        foil_summary_txt=foil_summary_txt,
    )
