"""Feature 1: One-Time 7-Card Cricut Joy Xtra Master SVG Generator (8.5 x 11 in US Letter)."""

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
    """Metadata returned after generating the 7-card master SVG."""

    output_path: Path
    page_width_in: float
    page_height_in: float
    width_in: float   # 7-card group bounding box width (in)
    height_in: float  # 7-card group bounding box height (in)
    width_mm: float
    height_mm: float
    card_width_mm: float
    card_height_mm: float
    gap_mm: float


def compute_svg_layout_mm(
    card_width_mm: float = 62.7,
    card_height_mm: float = 87.6,
    gap_mm: float = 0.5,
) -> tuple[float, float, list[tuple[str, float, float, float, float]]]:
    """Compute 7-card T-shape bounding box and 7 sharp-cornered rectangles in mm (origin at 0,0).

    Layout (T-Shape):
      - Slot 1 (Top): 1 sideways rectangle (card_height_mm x card_width_mm), horizontally centered.
      - Slots 2-4 (Middle): 3 upright rectangles (card_width_mm x card_height_mm) side-by-side.
      - Slots 5-7 (Bottom): 3 upright rectangles (card_width_mm x card_height_mm) side-by-side.

    Returns:
      (layout_w_mm, layout_h_mm, [(id, x_mm, y_mm, w_mm, h_mm), ...])
    """
    if card_width_mm <= 0 or card_height_mm <= 0:
        raise ValueError("Card dimensions must be positive.")
    if gap_mm < 0:
        raise ValueError("Card gap cannot be negative.")

    row_w_mm = 3.0 * card_width_mm + 2.0 * gap_mm
    top_w_mm = card_height_mm
    top_h_mm = card_width_mm

    total_w_mm = max(row_w_mm, top_w_mm)
    total_h_mm = top_h_mm + gap_mm + card_height_mm + gap_mm + card_height_mm

    rects: list[tuple[str, float, float, float, float]] = []

    # Slot 1: Top sideways card, centered horizontally
    top_x = (total_w_mm - top_w_mm) / 2.0
    rects.append(("slot_1_top_sideways", top_x, 0.0, top_w_mm, top_h_mm))

    # Horizontal offset for the 3-card rows (0.0 for standard card aspect ratios)
    row_x_start = (total_w_mm - row_w_mm) / 2.0

    # Slots 2-4: Middle row, left to right
    mid_y = top_h_mm + gap_mm
    for i in range(3):
        x = row_x_start + i * (card_width_mm + gap_mm)
        rects.append((f"slot_{i + 2}_mid_{i + 1}", x, mid_y, card_width_mm, card_height_mm))

    # Slots 5-7: Bottom row, left to right
    bot_y = mid_y + card_height_mm + gap_mm
    for i in range(3):
        x = row_x_start + i * (card_width_mm + gap_mm)
        rects.append((f"slot_{i + 5}_bot_{i + 1}", x, bot_y, card_width_mm, card_height_mm))

    return total_w_mm, total_h_mm, rects


def generate_master_svg(
    output_path: Path | str,
    card_width_mm: float = 62.7,
    card_height_mm: float = 87.6,
    gap_mm: float = 0.5,
) -> SvgExportResult:
    """Export an 8.5 x 11 in US Letter SVG with the 7 sharp-cornered black card boxes centered inside.

    Uses explicit US Letter inch dimensions (width="8.5000in" height="11.0000in") and a matching
    72-DPI viewBox (0 0 612.0000 792.0000), placing ONLY the 7 card rectangles centered within
    the printable area so everything aligns cleanly with Cricut's Print Then Cut perimeter.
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

    # Center the 7-card group inside the 8.5 x 11 in US Letter page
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
        f"  <!-- Cricut Joy Xtra 7-Card Master Template on US Letter 8.5 x 11 in "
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
