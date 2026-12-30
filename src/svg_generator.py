"""Feature 1: One-Time 6-Card (2x3 Upright) Cricut Joy Xtra Master SVG Generator."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

MM_PER_INCH = 25.4
SVG_DPI = 72.0
US_LETTER_W_IN = 8.5
US_LETTER_H_IN = 11.0
US_LETTER_W_MM = US_LETTER_W_IN * MM_PER_INCH  # 215.9 mm
US_LETTER_H_MM = US_LETTER_H_IN * MM_PER_INCH  # 279.4 mm


@dataclass(frozen=True)
class SvgExportResult:
    """Metadata returned after generating the 6-card master SVG."""

    output_path: Path
    page_width_in: float
    page_height_in: float
    width_in: float   # 6-card group bounding box width (in)
    height_in: float  # 6-card group bounding box height (in)
    width_mm: float
    height_mm: float
    card_width_mm: float
    card_height_mm: float
    gap_mm: float


def compute_svg_layout_mm(
    card_width_mm: float = 62.7,
    card_height_mm: float = 87.6,
    gap_mm: float = 0.4,
) -> tuple[float, float, list[tuple[str, float, float, float, float]]]:
    """Compute 6-card (2 rows x 3 upright columns) bounding box and sharp-cornered rectangles in mm.

    Default (62.7 x 87.6 mm cards, 0.4 mm gap):
      - Width:  188.9 mm (7.437 in <= 7.44 in Cricut US Letter Print Then Cut limit)
      - Height: 175.6 mm (6.913 in, well clear of all 4 corner sensor marks)

    Returns:
      (layout_w_mm, layout_h_mm, [(id, x_mm, y_mm, w_mm, h_mm), ...])
    """
    if card_width_mm <= 0 or card_height_mm <= 0:
        raise ValueError("Card dimensions must be positive.")
    if gap_mm < 0:
        raise ValueError("Card gap cannot be negative.")

    total_w_mm = 3.0 * card_width_mm + 2.0 * gap_mm
    total_h_mm = 2.0 * card_height_mm + gap_mm

    rects: list[tuple[str, float, float, float, float]] = []

    # Top row (Slots 1-3, left to right)
    for c in range(3):
        x = c * (card_width_mm + gap_mm)
        rects.append((f"slot_{c + 1}_top_{c + 1}", x, 0.0, card_width_mm, card_height_mm))

    # Bottom row (Slots 4-6, left to right)
    bot_y = card_height_mm + gap_mm
    for c in range(3):
        x = c * (card_width_mm + gap_mm)
        rects.append((f"slot_{c + 4}_bot_{c + 1}", x, bot_y, card_width_mm, card_height_mm))

    return total_w_mm, total_h_mm, rects


def generate_master_svg(
    output_path: Path | str,
    card_width_mm: float = 62.7,
    card_height_mm: float = 87.6,
    gap_mm: float = 0.4,
) -> SvgExportResult:
    """Export an 8.5 x 11 in US Letter SVG with 6 sharp-cornered upright black card boxes centered inside.

    Fits comfortably inside Cricut Joy Xtra's US Letter Print Then Cut printable zone
    (7.44 in x 6.91 in) with full clearance around all 4 corner registration marks.
    """
    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    layout_w_mm, layout_h_mm, rects_mm = compute_svg_layout_mm(
        card_width_mm=card_width_mm,
        card_height_mm=card_height_mm,
        gap_mm=gap_mm,
    )

    layout_w_in = layout_w_mm / MM_PER_INCH
    layout_h_in = layout_h_mm / MM_PER_INCH

    # Center the 6-card 2x3 grid inside the 8.5 x 11 in US Letter page
    offset_x_mm = max(0.0, (US_LETTER_W_MM - layout_w_mm) / 2.0)
    offset_y_mm = max(0.0, (US_LETTER_H_MM - layout_h_mm) / 2.0)

    vb_w = US_LETTER_W_IN * SVG_DPI   # 612.0 pt
    vb_h = US_LETTER_H_IN * SVG_DPI   # 792.0 pt
    mm_to_pt = SVG_DPI / MM_PER_INCH

    rect_lines = []
    for rect_id, x_mm, y_mm, w_mm, h_mm in rects_mm:
        x_pt = (offset_x_mm + x_mm) * mm_to_pt
        y_pt = (offset_y_mm + y_mm) * mm_to_pt
        w_pt = w_mm * mm_to_pt
        h_pt = h_mm * mm_to_pt
        rect_lines.append(
            f'  <rect id="{rect_id}" x="{x_pt:.4f}" y="{y_pt:.4f}" '
            f'width="{w_pt:.4f}" height="{h_pt:.4f}" rx="0" ry="0" '
            f'fill="#000000" stroke="none" />'
        )

    svg_content = (
        '<?xml version="1.0" encoding="UTF-8" standalone="no"?>\n'
        f'<svg xmlns="http://www.w3.org/2000/svg" version="1.1"\n'
        f'     width="{US_LETTER_W_IN:.4f}in" height="{US_LETTER_H_IN:.4f}in"\n'
        f'     viewBox="0 0 {vb_w:.4f} {vb_h:.4f}">\n'
        f"  <!-- Cricut Joy Xtra 6-Card (2x3) Master Template on US Letter 8.5 x 11 in "
        f"({card_width_mm:.2f} x {card_height_mm:.2f} mm cards, {gap_mm:.2f} mm gap) -->\n"
        + "\n".join(rect_lines)
        + "\n</svg>\n"
    )

    out_path.write_text(svg_content, encoding="utf-8")

    return SvgExportResult(
        output_path=out_path,
        page_width_in=US_LETTER_W_IN,
        page_height_in=US_LETTER_H_IN,
        width_in=layout_w_in,
        height_in=layout_h_in,
        width_mm=layout_w_mm,
        height_mm=layout_h_mm,
        card_width_mm=card_width_mm,
        card_height_mm=card_height_mm,
        gap_mm=gap_mm,
    )
