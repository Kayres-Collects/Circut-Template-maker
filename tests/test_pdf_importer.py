"""Tests for lossless PDF card extraction (embedded cards, 1-card pages, flattened 3x3 sheets)."""

from __future__ import annotations

import io
from pathlib import Path

import fitz
import numpy as np
from PIL import Image

from src.pdf_importer import extract_cards_from_pdf


def _make_solid_card_bytes(rgb: tuple[int, int, int], size: tuple[int, int] = (745, 1040), fmt: str = "PNG") -> bytes:
    img = Image.new("RGB", size, rgb)
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def test_embedded_3x3_pdf_lossless_and_duplicate_reuse(tmp_path: Path) -> None:
    """10 cards across 2 US Letter pages (6 unique + 4 identical basic lands) extracted losslessly."""
    pdf_path = tmp_path / "commander_sample.pdf"
    doc = fitz.open()

    land_bytes = _make_solid_card_bytes((20, 140, 40), size=(745, 1040), fmt="PNG")
    unique_colors = [
        (200, 30, 30),
        (30, 60, 210),
        (220, 180, 20),
        (160, 40, 180),
        (20, 180, 180),
        (210, 100, 30),
    ]
    unique_bytes = [_make_solid_card_bytes(c, size=(745, 1040), fmt="PNG") for c in unique_colors]

    # Page 1: 9 cards (3x3 grid), where 3 of them are the same basic land (shared xref)
    card_w_pt = 178.0
    card_h_pt = 248.0
    ox, oy = 36.0, 24.0

    p1 = doc.new_page(width=612.0, height=792.0)
    # Place 6 unique cards + 3 copies of land_bytes
    p1_items = [
        unique_bytes[0], unique_bytes[1], unique_bytes[2],
        land_bytes, unique_bytes[3], land_bytes,
        unique_bytes[4], unique_bytes[5], land_bytes,
    ]
    land_xref = 0
    for idx, data in enumerate(p1_items):
        r, c = divmod(idx, 3)
        rect = fitz.Rect(ox + c * (card_w_pt + 2), oy + r * (card_h_pt + 2),
                         ox + c * (card_w_pt + 2) + card_w_pt, oy + r * (card_h_pt + 2) + card_h_pt)
        if data is land_bytes and land_xref > 0:
            p1.insert_image(rect, xref=land_xref)
        else:
            xref = p1.insert_image(rect, stream=data)
            if data is land_bytes:
                land_xref = xref

    # Page 2: 1 more copy of the basic land
    p2 = doc.new_page(width=612.0, height=792.0)
    p2.insert_image(fitz.Rect(ox, oy, ox + card_w_pt, oy + card_h_pt), xref=land_xref)

    doc.save(str(pdf_path))
    doc.close()

    res = extract_cards_from_pdf(pdf_path, cache_root=tmp_path / "cache")
    assert res.pages_processed == 2
    assert len(res.card_paths) == 10
    assert res.unique_images_extracted == 7  # 6 unique + 1 shared land xref
    assert res.flattened_pages_cropped == 0

    # Verify reading order and lossless dimensions + exact RGB pixel values
    expected_colors = [
        unique_colors[0], unique_colors[1], unique_colors[2],
        (20, 140, 40), unique_colors[3], (20, 140, 40),
        unique_colors[4], unique_colors[5], (20, 140, 40),
        (20, 140, 40),
    ]
    for path_str, exp_rgb in zip(res.card_paths, expected_colors):
        with Image.open(path_str) as im:
            assert im.size == (745, 1040)
            assert im.getpixel((100, 100)) == exp_rgb


def test_single_card_per_page_pdf(tmp_path: Path) -> None:
    """1-card-per-page PDF (2.5 x 3.5 in pages) extracts each card losslessly."""
    pdf_path = tmp_path / "single_cards.pdf"
    doc = fitz.open()
    colors = [(180, 20, 20), (20, 180, 20), (20, 20, 180)]
    for col in colors:
        page = doc.new_page(width=180.0, height=252.0)  # 2.5 x 3.5 in
        page.insert_image(page.rect, stream=_make_solid_card_bytes(col, size=(816, 1110)))
    doc.save(str(pdf_path))
    doc.close()

    res = extract_cards_from_pdf(pdf_path, cache_root=tmp_path / "cache")
    assert len(res.card_paths) == 3
    for p, col in zip(res.card_paths, colors):
        with Image.open(p) as im:
            assert im.size == (816, 1110)
            assert im.getpixel((50, 50)) == col


def test_flattened_zero_gap_3x3_sheet_fallback(tmp_path: Path) -> None:
    """Flattened full-page 3x3 raster sheet (7 cards + 2 white slots) crops 7 cards cleanly."""
    # Build a 2550 x 3300 (300 DPI US Letter) flattened sheet with a zero-gap 3x3 card block
    sheet = np.full((3300, 2550, 3), 255, dtype=np.uint8)
    cw, ch = 744, 1038  # 3x3 = 2232 x 3114
    ox = (2550 - 3 * cw) // 2
    oy = (3300 - 3 * ch) // 2

    colors = [
        (200, 40, 40), (40, 200, 40), (40, 40, 200),
        (200, 200, 40), (200, 40, 200), (40, 200, 200),
        (120, 80, 40),
    ]
    for idx, col in enumerate(colors):
        r, c = divmod(idx, 3)
        y0 = oy + r * ch
        x0 = ox + c * cw
        sheet[y0 : y0 + ch, x0 : x0 + cw] = col

    buf = io.BytesIO()
    Image.fromarray(sheet, mode="RGB").save(buf, format="PNG")

    pdf_path = tmp_path / "flattened_sheet.pdf"
    doc = fitz.open()
    page = doc.new_page(width=612.0, height=792.0)
    page.insert_image(page.rect, stream=buf.getvalue())
    doc.save(str(pdf_path))
    doc.close()

    res = extract_cards_from_pdf(pdf_path, cache_root=tmp_path / "cache")
    assert res.flattened_pages_cropped == 1
    assert len(res.card_paths) == 7
    for p, col in zip(res.card_paths, colors):
        with Image.open(p) as im:
            assert abs(im.width - cw) <= 2
            assert abs(im.height - ch) <= 2
            assert im.getpixel((im.width // 2, im.height // 2)) == col
