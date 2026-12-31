"""Comprehensive end-to-end verification tests for Cricut Joy Xtra 600 DPI Proxy Studio (6-card 2x3)."""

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
)
from src.config import AppConfig
from src.models import CardItem
from src.pdf_exporter import compose_back_sheet, export_deck_pdfs
from src.preview_renderer import render_sheet_preview
from src.svg_generator import compute_svg_layout_mm, generate_master_svg
from src.template_detector import load_cricut_template

MM_PER_INCH = 25.4
PT_PER_MM = 72.0 / MM_PER_INCH


def _create_synthetic_cricut_template_pdf(
    pdf_path: Path,
    card_w_mm: float = 62.7,
    card_h_mm: float = 87.6,
    gap_mm: float = 0.4,
) -> Path:
    """Create a realistic US Letter Cricut Print-Then-Cut PDF with 4 L-shaped corner marks + 6 boxes."""
    doc = fitz.open()
    page = doc.new_page(width=612.0, height=792.0)  # 8.5 x 11 in

    # Draw 4 thin L-shaped black corner sensor marks
    margin = 24.0
    arm = 36.0
    thick = 4.0
    corners = [
        (fitz.Rect(margin, margin, margin + arm, margin + thick), fitz.Rect(margin, margin, margin + thick, margin + arm)),
        (fitz.Rect(612 - margin - arm, margin, 612 - margin, margin + thick), fitz.Rect(612 - margin - thick, margin, 612 - margin, margin + arm)),
        (fitz.Rect(margin, 792 - margin - thick, margin + arm, 792 - margin), fitz.Rect(margin, 792 - margin - arm, margin + thick, 792 - margin)),
        (fitz.Rect(612 - margin - arm, 792 - margin - thick, 612 - margin, 792 - margin), fitz.Rect(612 - margin - thick, 792 - margin - arm, 612 - margin, 792 - margin)),
    ]
    for r1, r2 in corners:
        page.draw_rect(r1, color=None, fill=(0, 0, 0))
        page.draw_rect(r2, color=None, fill=(0, 0, 0))

    # Draw the 6 solid black 2x3 upright rectangles centered on the US Letter page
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
    """Create an upright card with distinct quadrant colors (TL=Red, TR=Green, BL=Blue, BR=Yellow)."""
    w, h = size
    arr = np.zeros((h, w, 3), dtype=np.uint8)
    arr[: h // 2, : w // 2] = (255, 0, 0)
    arr[: h // 2, w // 2 :] = (0, 255, 0)
    arr[h // 2 :, : w // 2] = (0, 0, 255)
    arr[h // 2 :, w // 2 :] = (255, 255, 0)
    Image.fromarray(arr, mode="RGB").save(path)
    return path


def test_feature1_master_svg_generator(tmp_path: Path) -> None:
    svg_path = tmp_path / "cricut_6card_master.svg"
    res = generate_master_svg(svg_path, card_width_mm=62.7, card_height_mm=87.6, gap_mm=0.4)

    assert svg_path.is_file()
    assert res.page_width_in == 8.5
    assert res.page_height_in == 11.0
    # Strictly <= 7.44 in wide and well inside Cricut Print Then Cut height
    assert abs(res.width_in - (188.9 / 25.4)) < 1e-4
    assert res.width_in <= 7.44
    assert abs(res.height_in - (175.6 / 25.4)) < 1e-4
    assert res.height_in < 7.0

    tree = ET.parse(svg_path)
    root = tree.getroot()
    assert root.attrib["width"] == "8.5000in"
    assert root.attrib["height"] == "11.0000in"
    assert root.attrib["viewBox"] == "0 0 612.0000 792.0000"

    ns = {"svg": "http://www.w3.org/2000/svg"}
    rects = root.findall("svg:rect", ns)
    assert len(rects) == 6

    for r in rects:
        assert r.attrib["fill"] == "#000000"
        assert r.attrib["rx"] == "0"
        assert r.attrib["ry"] == "0"
        assert float(r.attrib["x"]) > 20.0
        assert float(r.attrib["y"]) > 50.0
        assert float(r.attrib["height"]) > float(r.attrib["width"])


def test_feature2_template_detection_and_marks_overlay(tmp_path: Path) -> None:
    pdf_path = _create_synthetic_cricut_template_pdf(tmp_path / "cricut_template.pdf")
    tpl = load_cricut_template(pdf_path, dpi=600)

    assert tpl.page_width == 5100
    assert tpl.page_height == 6600
    assert len(tpl.slots) == 6

    top = tpl.slots[0:3]
    bot = tpl.slots[3:6]
    assert all(not s.is_sideways for s in tpl.slots)
    assert top[0].x < top[1].x < top[2].x
    assert bot[0].x < bot[1].x < bot[2].x
    assert top[0].y < bot[0].y

    overlay_arr = np.asarray(tpl.marks_overlay)
    for slot in tpl.slots:
        cx = slot.x + slot.w // 2
        cy = slot.y + slot.h // 2
        assert tuple(overlay_arr[cy, cx]) == (255, 255, 255)

    # All 4 corner L-shaped sensor marks remain black (untouched)
    assert tuple(overlay_arr[210, 210]) == (0, 0, 0)
    assert tuple(overlay_arr[210, 5100 - 210]) == (0, 0, 0)
    assert tuple(overlay_arr[6600 - 210, 210]) == (0, 0, 0)
    assert tuple(overlay_arr[6600 - 210, 5100 - 210]) == (0, 0, 0)


def test_feature4_back_alignment_math_and_orientation(tmp_path: Path) -> None:
    pdf_path = _create_synthetic_cricut_template_pdf(tmp_path / "cricut_template.pdf")
    tpl = load_cricut_template(pdf_path, dpi=600)

    slot0 = tpl.slots[0]
    assert compute_front_rotation_ccw(slot0) == 0

    bp_short = compute_back_placement(slot0, tpl.page_width, tpl.page_height, flip_mode="short_edge")
    assert bp_short.x == slot0.x
    assert bp_short.y == tpl.page_height - (slot0.y + slot0.h)
    assert bp_short.rotation_ccw == 180

    bp_long = compute_back_placement(slot0, tpl.page_width, tpl.page_height, flip_mode="long_edge")
    assert bp_long.x == tpl.page_width - (slot0.x + slot0.w)
    assert bp_long.y == slot0.y
    assert bp_long.rotation_ccw == 0

    bp_nudge = compute_back_placement(
        slot0, tpl.page_width, tpl.page_height, flip_mode="short_edge", nudge_x_mm=1.0, nudge_y_mm=-0.5, dpi=600
    )
    assert bp_nudge.x == bp_short.x + round(600 / 25.4)
    assert bp_nudge.y == bp_short.y - round(300 / 25.4)

    quad_card = _make_quadrant_card(tmp_path / "quad.png")
    cfg = AppConfig(default_back_path=str(quad_card), flip_mode="short_edge", back_bleed_expand_mm=0.0)
    sheet_cards = [CardItem(image_path=str(quad_card))] + [None] * 5
    back_img, _ = compose_back_sheet(tpl, sheet_cards, cfg)
    back_arr = np.asarray(back_img)

    # Corner marks must NOT exist on back page
    assert tuple(back_arr[210, 210]) == (255, 255, 255)
    assert tuple(back_arr[6600 - 210, 5100 - 210]) == (255, 255, 255)

    # Upright slot rotated 180 deg: BR(Yellow) moves to TL
    tl_px = back_arr[bp_short.y + 50, bp_short.x + 50]
    assert tl_px[0] > 200 and tl_px[1] > 200 and tl_px[2] < 50


def test_feature5_auto_bleed_trim(tmp_path: Path) -> None:
    assert not needs_auto_bleed_trim(745, 1040)
    scryfall_img = Image.new("RGB", (745, 1040), (10, 20, 30))
    out_scry, trimmed_scry = apply_bleed_trim(scryfall_img, bleed_mode="auto", global_auto_trim=True)
    assert not trimmed_scry
    assert out_scry.size == (745, 1040)

    assert needs_auto_bleed_trim(816, 1110)
    mpc_img = Image.new("RGB", (816, 1110), (40, 50, 60))
    out_mpc, trimmed_mpc = apply_bleed_trim(mpc_img, bleed_mode="auto", global_auto_trim=True)
    assert trimmed_mpc
    expected_w = 816 - 2 * round(816 * 0.0435)
    expected_h = 1110 - 2 * round(1110 * 0.0319)
    assert out_mpc.size == (expected_w, expected_h)
    assert 0.710 <= (out_mpc.width / out_mpc.height) <= 0.722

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

    cfg_file = tmp_path / "config.json"
    cfg.save(cfg_file)
    reloaded = AppConfig.load(cfg_file)
    assert reloaded.template_pdf_path == cfg.template_pdf_path
    assert reloaded.default_back_path == cfg.default_back_path
    assert reloaded.back_bleed_expand_mm == 1.0

    # 8-item deck (2 sheets of 6): includes 1 empty slot and 2 DFC cards
    deck = [
        CardItem(image_path=str(clean_card)),
        CardItem(image_path=str(mpc_card), custom_back_path=str(dfc_back)),
        CardItem(image_path=None),  # Empty slot
        CardItem(image_path=str(clean_card)),
        CardItem(image_path=str(mpc_card)),
        CardItem(image_path=str(clean_card)),
        CardItem(image_path=str(clean_card), custom_back_path=str(dfc_back)),
        CardItem(image_path=str(mpc_card)),
    ]

    prev_f = render_sheet_preview(tpl, deck[:6], cfg, side="front", selected_slot_index=1, is_foil=True)
    prev_b = render_sheet_preview(tpl, deck[:6], cfg, side="back", selected_slot_index=1, is_foil=True)
    assert len(prev_f.hitboxes) == 6
    assert len(prev_b.hitboxes) == 6
    assert prev_f.image.height == 760
    assert prev_b.image.height == 760

    res = export_deck_pdfs(tpl, deck, cfg, tmp_path / "out", foil_sheets={0})
    assert res.page_count == 2
    assert res.total_cards_placed == 7  # 8 items minus 1 empty slot
    assert res.trimmed_front_count == 3  # 3 MPC cards
    assert res.trimmed_back_count == 2   # 2 MPC DFC backs
    assert res.fronts_pdf.is_file()
    assert res.backs_pdf.is_file()
    assert len(res.png_paths) == 4
    assert res.foil_sheet_numbers == [1]
    assert any("_FOIL_" in p.name for p in res.png_paths)

    # Verify crisp black star in top-center white margin above Slot 2 on Sheet 1 (FOIL), white on Sheet 2
    top_mid = tpl.slots[1]
    cx = int(round(top_mid.x + top_mid.w / 2.0))
    cy = int(round(max(24.0, top_mid.y * 0.55)))
    front_p1_png = next(p for p in res.png_paths if p.name.startswith("front_page_01"))
    front_p2_png = next(p for p in res.png_paths if p.name.startswith("front_page_02"))
    with Image.open(front_p1_png) as im1, Image.open(front_p2_png) as im2:
        assert im1.getpixel((cx, cy)) == (0, 0, 0)
        assert im2.getpixel((cx, cy)) == (255, 255, 255)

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


def test_back_side_bleed_and_reverse_page_order(tmp_path: Path) -> None:
    """Verify back-side edge-extend bleed toggle and reverse page ordering (Page N -> 1) in backs_600dpi.pdf."""
    pdf_path = _create_synthetic_cricut_template_pdf(tmp_path / "cricut_template.pdf")
    tpl = load_cricut_template(pdf_path, dpi=600)

    front_card = _make_quadrant_card(tmp_path / "front.png")
    green_back = tmp_path / "green_back.png"
    blue_back = tmp_path / "blue_back.png"
    Image.new("RGB", (745, 1040), (20, 200, 30)).save(green_back)
    Image.new("RGB", (745, 1040), (25, 40, 220)).save(blue_back)

    # Sheet 1: 6 cards with green default back; Sheet 2: 1 card with blue custom back
    deck = [CardItem(image_path=str(front_card)) for _ in range(6)] + [
        CardItem(image_path=str(front_card), custom_back_path=str(blue_back))
    ]

    # 1) Back bleed ENABLED (extend 1.5 mm) + reverse_backs=True
    cfg_on = AppConfig(
        default_back_path=str(green_back),
        flip_mode="short_edge",
        back_bleed_enabled=True,
        back_bleed_expand_mm=1.5,
        back_bleed_mode="extend",
        reverse_backs=True,
    )
    res = export_deck_pdfs(tpl, deck, cfg_on, tmp_path / "out_rev")
    assert res.backs_reversed is True
    assert res.page_count == 2

    slot0 = tpl.slots[0]
    bp0 = compute_back_placement(slot0, tpl.page_width, tpl.page_height, flip_mode="short_edge")

    with fitz.open(str(res.backs_pdf)) as bdoc:
        assert len(bdoc) == 2
        # Page 1 of backs_600dpi.pdf must be Sheet 2 (BLUE back) when reversed!
        p1_bytes = bdoc.extract_image(bdoc[0].get_images(full=True)[0][0])["image"]
        p2_bytes = bdoc.extract_image(bdoc[1].get_images(full=True)[0][0])["image"]
        import io as _io

        with Image.open(_io.BytesIO(p1_bytes)) as b_p1, Image.open(_io.BytesIO(p2_bytes)) as b_p2:
            # Center of Slot 0's mirrored back on Page 1 is BLUE (Sheet 2)
            px1 = b_p1.getpixel((bp0.x + 100, bp0.y + 100))
            assert px1[2] > 180 and px1[1] < 80
            # Edge-extend bleed 10px OUTSIDE the left cut edge is ALSO BLUE!
            bleed_px = b_p1.getpixel((bp0.x - 10, bp0.y + 100))
            assert bleed_px[2] > 180 and bleed_px[1] < 80

            # Page 2 of backs_600dpi.pdf must be Sheet 1 (GREEN back)!
            px2 = b_p2.getpixel((bp0.x + 100, bp0.y + 100))
            assert px2[1] > 170 and px2[2] < 80

    # 2) Back bleed DISABLED -> 10px outside left cut edge must stay pure white
    cfg_off = AppConfig(
        default_back_path=str(green_back),
        flip_mode="short_edge",
        back_bleed_enabled=False,
        back_bleed_expand_mm=2.0,
    )
    back_img_off, _ = compose_back_sheet(tpl, deck[:6], cfg_off)
    assert back_img_off.getpixel((bp0.x - 10, bp0.y + 100)) == (255, 255, 255)

