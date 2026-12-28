"""Comprehensive end-to-end verification tests for Cricut Joy Xtra 600 DPI Proxy Studio."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import fitz
import numpy as np
from PIL import Image

from src.card_processor import (
    apply_bleed_trim,
    compute_back_placement,
    compute_front_rotation_ccw,
    needs_auto_bleed_trim,
    prepare_card_image,
)
from src.config import AppConfig
from src.models import CardItem
from src.pdf_exporter import compose_back_sheet, compose_front_sheet, export_deck_pdfs
from src.preview_renderer import render_sheet_preview
from src.svg_generator import compute_svg_layout_mm, generate_master_svg
from src.template_detector import load_cricut_template

MM_PER_INCH = 25.4
PT_PER_MM = 72.0 / MM_PER_INCH


def _create_synthetic_cricut_template_pdf(
    pdf_path: Path,
    card_w_mm: float = 62.7,
    card_h_mm: float = 87.6,
    gap_mm: float = 0.5,
) -> Path:
    """Create a realistic US Letter Cricut Print-Then-Cut PDF with 4 L-shaped corner marks + 7 boxes."""
    doc = fitz.open()
    page = doc.new_page(width=612.0, height=792.0)  # 8.5 x 11 in

    # Draw 4 thin L-shaped black corner sensor marks (typical Cricut Print Then Cut marks)
    margin = 24.0
    arm = 36.0
    thick = 4.0
    corners = [
        # Top-left L
        (fitz.Rect(margin, margin, margin + arm, margin + thick), fitz.Rect(margin, margin, margin + thick, margin + arm)),
        # Top-right L
        (fitz.Rect(612 - margin - arm, margin, 612 - margin, margin + thick), fitz.Rect(612 - margin - thick, margin, 612 - margin, margin + arm)),
        # Bottom-left L
        (fitz.Rect(margin, 792 - margin - thick, margin + arm, 792 - margin), fitz.Rect(margin, 792 - margin - arm, margin + thick, 792 - margin)),
        # Bottom-right L
        (fitz.Rect(612 - margin - arm, 792 - margin - thick, 612 - margin, 792 - margin), fitz.Rect(612 - margin - thick, 792 - margin - arm, 612 - margin, 792 - margin)),
    ]
    for r1, r2 in corners:
        page.draw_rect(r1, color=None, fill=(0, 0, 0))
        page.draw_rect(r2, color=None, fill=(0, 0, 0))

    # Draw the 7 solid black T-shape rectangles centered on the US Letter page
    total_w_mm, total_h_mm, rects_mm = compute_svg_layout_mm(card_w_mm, card_h_mm, gap_mm)
    ox = (612.0 - total_w_mm * PT_PER_MM) / 2.0
    oy = (792.0 - total_h_mm * PT_PER_MM) / 2.0

    for _rid, x_mm, y_mm, w_mm, h_mm in rects_mm:
        r = fitz.Rect(
            ox + x_mm * PT_PER_MM,
            oy + y_mm * PT_PER_MM,
            ox + (x_mm + w_mm) * PT_PER_MM,
            oy + (y_mm + h_mm) * PT_PER_MM,
        )
        page.draw_rect(r, color=None, fill=(0, 0, 0))

    doc.save(str(pdf_path))
    doc.close()
    return pdf_path


def _make_quadrant_card(path: Path, size: tuple[int, int] = (745, 1040)) -> Path:
    """Create an upright card with distinct quadrant colors to verify rotation & orientation.

    Top-Left: Red (255, 0, 0)
    Top-Right: Green (0, 255, 0)
    Bottom-Left: Blue (0, 0, 255)
    Bottom-Right: Yellow (255, 255, 0)
    """
    w, h = size
    arr = np.zeros((h, w, 3), dtype=np.uint8)
    arr[: h // 2, : w // 2] = (255, 0, 0)      # TL = Red
    arr[: h // 2, w // 2 :] = (0, 255, 0)      # TR = Green
    arr[h // 2 :, : w // 2] = (0, 0, 255)      # BL = Blue
    arr[h // 2 :, w // 2 :] = (255, 255, 0)    # BR = Yellow
    Image.fromarray(arr, mode="RGB").save(path)
    return path


def test_feature1_master_svg_generator(tmp_path: Path) -> None:
    svg_path = tmp_path / "cricut_7card_master.svg"
    res = generate_master_svg(svg_path, card_width_mm=62.7, card_height_mm=87.6, gap_mm=0.5)

    assert svg_path.is_file()
    # Overall SVG page is 8.5 x 11 in US Letter
    assert res.page_width_in == 8.5
    assert res.page_height_in == 11.0
    # 7-card group fits cleanly inside Cricut's Print Then Cut perimeter
    assert abs(res.width_in - (189.1 / 25.4)) < 1e-4
    assert abs(res.height_in - (238.9 / 25.4)) < 1e-4

    tree = ET.parse(svg_path)
    root = tree.getroot()
    assert root.attrib["width"] == "8.5000in"
    assert root.attrib["height"] == "11.0000in"
    assert root.attrib["viewBox"] == "0 0 612.0000 792.0000"

    ns = {"svg": "http://www.w3.org/2000/svg"}
    rects = root.findall("svg:rect", ns)
    assert len(rects) == 7

    for r in rects:
        assert r.attrib["fill"] == "#000000"
        assert r.attrib["rx"] == "0"
        assert r.attrib["ry"] == "0"
        # Centered inside 8.5 x 11 in (not flush against 0,0)
        assert float(r.attrib["x"]) > 20.0
        assert float(r.attrib["y"]) > 20.0

    # First rect is sideways (w > h), next 6 are upright (h > w)
    assert float(rects[0].attrib["width"]) > float(rects[0].attrib["height"])
    for r in rects[1:]:
        assert float(r.attrib["height"]) > float(r.attrib["width"])


def test_feature2_template_detection_and_marks_overlay(tmp_path: Path) -> None:
    pdf_path = _create_synthetic_cricut_template_pdf(tmp_path / "cricut_template.pdf")
    tpl = load_cricut_template(pdf_path, dpi=600)

    assert tpl.page_width == 5100
    assert tpl.page_height == 6600
    assert len(tpl.slots) == 7

    # Slot 1: top sideways
    assert tpl.slots[0].is_sideways
    # Slots 2-4: middle row upright, L->R
    mid = tpl.slots[1:4]
    assert all(not s.is_sideways for s in mid)
    assert mid[0].x < mid[1].x < mid[2].x
    # Slots 5-7: bottom row upright, L->R
    bot = tpl.slots[4:7]
    assert all(not s.is_sideways for s in bot)
    assert bot[0].x < bot[1].x < bot[2].x
    assert mid[0].y < bot[0].y

    # Verify marks-only overlay: all 7 card box interiors are pure white
    overlay_arr = np.asarray(tpl.marks_overlay)
    for slot in tpl.slots:
        cx = slot.x + slot.w // 2
        cy = slot.y + slot.h // 2
        assert tuple(overlay_arr[cy, cx]) == (255, 255, 255)

    # Verify 4 corner L-shaped sensor marks remain black (untouched!)
    # Top-left mark is around (24pt * 600/72 = 200px)
    assert tuple(overlay_arr[210, 210]) == (0, 0, 0)
    assert tuple(overlay_arr[210, 5100 - 210]) == (0, 0, 0)
    assert tuple(overlay_arr[6600 - 210, 210]) == (0, 0, 0)
    assert tuple(overlay_arr[6600 - 210, 5100 - 210]) == (0, 0, 0)


def test_feature4_back_alignment_math_and_orientation(tmp_path: Path) -> None:
    pdf_path = _create_synthetic_cricut_template_pdf(tmp_path / "cricut_template.pdf")
    tpl = load_cricut_template(pdf_path, dpi=600)

    # Default short-edge flip (No-Rotate Reload / Top-to-Bottom Flip)
    top_slot = tpl.slots[0]
    mid_slot = tpl.slots[1]

    bp_top = compute_back_placement(top_slot, tpl.page_width, tpl.page_height, flip_mode="short_edge")
    assert bp_top.x == top_slot.x
    assert bp_top.y == tpl.page_height - (top_slot.y + top_slot.h)
    assert bp_top.rotation_ccw == 90  # Same as front (90 CCW)
    assert compute_front_rotation_ccw(top_slot) == 90

    bp_mid = compute_back_placement(mid_slot, tpl.page_width, tpl.page_height, flip_mode="short_edge")
    assert bp_mid.x == mid_slot.x
    assert bp_mid.y == tpl.page_height - (mid_slot.y + mid_slot.h)
    assert bp_mid.rotation_ccw == 180  # Upside down

    # Optional long-edge flip (Book Flip / Left-to-Right)
    bp_top_book = compute_back_placement(top_slot, tpl.page_width, tpl.page_height, flip_mode="long_edge")
    assert bp_top_book.x == tpl.page_width - (top_slot.x + top_slot.w)
    assert bp_top_book.y == top_slot.y
    assert bp_top_book.rotation_ccw == 270

    bp_mid_book = compute_back_placement(mid_slot, tpl.page_width, tpl.page_height, flip_mode="long_edge")
    assert bp_mid_book.x == tpl.page_width - (mid_slot.x + mid_slot.w)
    assert bp_mid_book.y == mid_slot.y
    assert bp_mid_book.rotation_ccw == 0

    # Verify fine-tune nudge (+1.0 mm X, -0.5 mm Y at 600 DPI)
    bp_nudge = compute_back_placement(
        mid_slot, tpl.page_width, tpl.page_height, flip_mode="short_edge", nudge_x_mm=1.0, nudge_y_mm=-0.5, dpi=600
    )
    assert bp_nudge.x == bp_mid.x + round(600 / 25.4)
    assert bp_nudge.y == bp_mid.y - round(300 / 25.4)

    # Pixel-level orientation verification on composed back sheet (no registration marks!)
    quad_card = _make_quadrant_card(tmp_path / "quad.png")
    cfg = AppConfig(default_back_path=str(quad_card), flip_mode="short_edge", back_bleed_expand_mm=0.0)
    sheet_cards = [CardItem(image_path=str(quad_card))] + [CardItem(image_path=str(quad_card))] + [None] * 5
    back_img, _ = compose_back_sheet(tpl, sheet_cards, cfg)
    back_arr = np.asarray(back_img)

    # Corner marks must NOT exist on back page
    assert tuple(back_arr[210, 210]) == (255, 255, 255)
    assert tuple(back_arr[6600 - 210, 5100 - 210]) == (255, 255, 255)

    # Slot 2 (upright, rotated 180 deg): TL(Red) moves to BR, BR(Yellow) moves to TL
    tl_px = back_arr[bp_mid.y + 50, bp_mid.x + 50]
    assert tl_px[0] > 200 and tl_px[1] > 200 and tl_px[2] < 50  # Yellow

    # Slot 1 (sideways, rotated 90 CCW): original TR(Green) moves to TL
    top_tl_px = back_arr[bp_top.y + 50, bp_top.x + 50]
    assert top_tl_px[0] < 50 and top_tl_px[1] > 200 and top_tl_px[2] < 50  # Green


def test_feature5_auto_bleed_trim(tmp_path: Path) -> None:
    # Scryfall clean ratio: 745 x 1040 -> 0.7163 <= 0.725 (no trim)
    assert not needs_auto_bleed_trim(745, 1040)
    scryfall_img = Image.new("RGB", (745, 1040), (10, 20, 30))
    out_scry, trimmed_scry = apply_bleed_trim(scryfall_img, bleed_mode="auto", global_auto_trim=True)
    assert not trimmed_scry
    assert out_scry.size == (745, 1040)

    # MPC baked-in bleed ratio: 816 x 1110 -> 0.7351 > 0.725 (auto-trim 4.35% L/R, 3.19% T/B)
    assert needs_auto_bleed_trim(816, 1110)
    mpc_img = Image.new("RGB", (816, 1110), (40, 50, 60))
    out_mpc, trimmed_mpc = apply_bleed_trim(mpc_img, bleed_mode="auto", global_auto_trim=True)
    assert trimmed_mpc
    expected_w = 816 - 2 * round(816 * 0.0435)
    expected_h = 1110 - 2 * round(1110 * 0.0319)
    assert out_mpc.size == (expected_w, expected_h)
    # Restored aspect ratio is ~63/88 (0.716)
    assert 0.710 <= (out_mpc.width / out_mpc.height) <= 0.722

    # Per-card override: no_trim skips even MPC bleed
    out_skip, trimmed_skip = apply_bleed_trim(mpc_img, bleed_mode="no_trim", global_auto_trim=True)
    assert not trimmed_skip
    assert out_skip.size == (816, 1110)


def test_feature6_end_to_end_export_and_preview_and_config(tmp_path: Path) -> None:
    pdf_path = _create_synthetic_cricut_template_pdf(tmp_path / "cricut_template.pdf")
    tpl = load_cricut_template(pdf_path, dpi=600)

    clean_card = _make_quadrant_card(tmp_path / "clean_card.png", size=(745, 1040))
    mpc_card = _make_quadrant_card(tmp_path / "mpc_card.png", size=(816, 1110))
    default_back = _make_quadrant_card(tmp_path / "default_back.png", size=(745, 1040))
    dfc_back = _make_quadrant_card(tmp_path / "dfc_back.png", size=(816, 1110))

    cfg = AppConfig(
        template_pdf_path=str(pdf_path),
        default_back_path=str(default_back),
        output_dir=str(tmp_path / "out"),
        flip_mode="short_edge",
        back_bleed_expand_mm=1.0,
        auto_trim_bleed=True,
        export_pngs=True,
    )

    # Config persistence round-trip
    cfg_file = tmp_path / "config.json"
    cfg.save(cfg_file)
    reloaded = AppConfig.load(cfg_file)
    assert reloaded.template_pdf_path == cfg.template_pdf_path
    assert reloaded.default_back_path == cfg.default_back_path
    assert reloaded.back_bleed_expand_mm == 1.0

    # 9-item deck (2 sheets): includes 1 empty slot and 2 DFC cards
    deck = [
        CardItem(image_path=str(clean_card)),
        CardItem(image_path=str(mpc_card), custom_back_path=str(dfc_back)),
        CardItem(image_path=None),  # Empty slot
        CardItem(image_path=str(clean_card)),
        CardItem(image_path=str(mpc_card)),
        CardItem(image_path=str(clean_card)),
        CardItem(image_path=str(clean_card)),
        CardItem(image_path=str(clean_card), custom_back_path=str(dfc_back)),
        CardItem(image_path=str(mpc_card)),
    ]

    # Live preview rendering (Front & Back, including FOIL banner)
    prev_f = render_sheet_preview(tpl, deck[:7], cfg, side="front", selected_slot_index=1, is_foil=True)
    prev_b = render_sheet_preview(tpl, deck[:7], cfg, side="back", selected_slot_index=1, is_foil=True)
    assert len(prev_f.hitboxes) == 7
    assert len(prev_b.hitboxes) == 7
    assert prev_f.image.height == 760
    assert prev_b.image.height == 760

    # Full 600 DPI PDF + PNG export with Sheet 1 (index 0) marked as FOIL
    res = export_deck_pdfs(tpl, deck, cfg, tmp_path / "out", foil_sheets={0})
    assert res.page_count == 2
    assert res.total_cards_placed == 8  # 9 items minus 1 empty slot
    assert res.trimmed_front_count == 3  # 3 MPC cards
    assert res.trimmed_back_count == 2   # 2 MPC DFC backs
    assert res.fronts_pdf.is_file()
    assert res.backs_pdf.is_file()
    assert len(res.png_paths) == 4  # 2 fronts + 2 backs
    assert res.foil_sheet_numbers == [1]
    assert any("_FOIL_" in p.name for p in res.png_paths)

    # Verify crisp black star was drawn in the white space left of Slot 1 on Sheet 1 (FOIL)
    # and NOT drawn on Sheet 2 (non-FOIL)
    cx = int(round((tpl.slots[1].x + tpl.slots[0].x) / 2.0))
    cy = int(round(tpl.slots[0].y + tpl.slots[0].h / 2.0))
    front_p1_png = next(p for p in res.png_paths if p.name.startswith("front_page_01"))
    front_p2_png = next(p for p in res.png_paths if p.name.startswith("front_page_02"))
    with Image.open(front_p1_png) as im1, Image.open(front_p2_png) as im2:
        assert im1.getpixel((cx, cy)) == (0, 0, 0)
        assert im2.getpixel((cx, cy)) == (255, 255, 255)

    # Verify exported PDFs are exact US Letter 2-page lossless 600 DPI PDFs
    with fitz.open(str(res.fronts_pdf)) as fdoc, fitz.open(str(res.backs_pdf)) as bdoc:
        assert len(fdoc) == 2
        assert len(bdoc) == 2
        for page in list(fdoc) + list(bdoc):
            assert abs(page.rect.width - 612.0) < 0.1
            assert abs(page.rect.height - 792.0) < 0.1
            imgs = page.get_images(full=True)
            assert len(imgs) == 1
            xref = imgs[0][0]
            base = fdoc.extract_image(xref) if page.parent is fdoc else bdoc.extract_image(xref)
            assert base["width"] == 5100
            assert base["height"] == 6600
