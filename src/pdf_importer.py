"""Lossless PDF Card Extractor for Commander decks and multi-card proxy PDFs.

Supports:
  1. Direct lossless embedded image extraction (MTGPrint, Proxxied, Scryfall, MPCFill,
     1-card-per-page PDFs) — writes original raw image bytes with zero re-encoding and
     preserves exact reading order and duplicate copies (e.g. basic lands).
  2. Flattened sheet fallback (3x3 gapped or zero-gap grids, or other multi-card layouts) —
     extracts at full native image resolution (or 600 DPI) and crops each card losslessly.
"""

from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import cv2
import fitz  # PyMuPDF
import numpy as np
from PIL import Image

from .config import get_app_base_dir

ProgressCallback = Callable[[int, int, str], None]

MIN_CARD_PX = 150
UPRIGHT_RATIO_RANGE = (0.55, 0.85)
SIDEWAYS_RATIO_RANGE = (1.18, 1.82)
DIRECT_RAW_EXTS = {"png", "jpg", "jpeg", "webp"}


@dataclass(frozen=True)
class PdfImportResult:
    """Summary returned after extracting cards from one or more PDF files."""

    card_paths: list[str]
    pages_processed: int
    unique_images_extracted: int
    flattened_pages_cropped: int
    cache_dir: Path


def _is_card_aspect(w: float, h: float) -> bool:
    if w <= 0 or h <= 0:
        return False
    r = w / h
    return (UPRIGHT_RATIO_RANGE[0] <= r <= UPRIGHT_RATIO_RANGE[1]) or (
        SIDEWAYS_RATIO_RANGE[0] <= r <= SIDEWAYS_RATIO_RANGE[1]
    )


def _sort_reading_order(boxes: list[tuple[float, float, float, float, object]]) -> list[tuple[float, float, float, float, object]]:
    """Sort (x0, y0, x1, y1, payload) tuples top-to-bottom in rows, left-to-right per row."""
    if not boxes:
        return []
    heights = [max(1.0, b[3] - b[1]) for b in boxes]
    row_tol = float(np.median(heights)) * 0.35

    sorted_by_y = sorted(boxes, key=lambda b: (b[1], b[0]))
    rows: list[list[tuple[float, float, float, float, object]]] = []
    for box in sorted_by_y:
        if not rows:
            rows.append([box])
            continue
        prev_row_y = rows[-1][0][1]
        if abs(box[1] - prev_row_y) <= row_tol:
            rows[-1].append(box)
        else:
            rows.append([box])

    ordered: list[tuple[float, float, float, float, object]] = []
    for row in rows:
        row.sort(key=lambda b: b[0])
        ordered.extend(row)
    return ordered


def _extract_xref_lossless(
    doc: fitz.Document,
    xref: int,
    out_dir: Path,
    xref_cache: dict[int, str],
) -> Optional[str]:
    """Extract an embedded PDF image XObject losslessly, caching by xref."""
    if xref in xref_cache:
        return xref_cache[xref]

    info = doc.extract_image(xref)
    if not info or not info.get("image"):
        return None

    ext = str(info.get("ext", "")).lower()
    smask = int(info.get("smask", 0) or 0)
    colorspace = int(info.get("colorspace", 3) or 3)
    raw_bytes: bytes = info["image"]

    # Direct raw byte write (zero re-encoding, 100% lossless) when standard RGB/Gray without alpha mask
    if ext in DIRECT_RAW_EXTS and smask == 0 and colorspace in (1, 3):
        out_path = out_dir / f"xref_{xref:05d}.{ext}"
        if not out_path.exists():
            out_path.write_bytes(raw_bytes)
        xref_cache[xref] = str(out_path)
        return str(out_path)

    # Otherwise decode via PyMuPDF Pixmap (handles CMYK, JP2, smask alpha, etc.) -> lossless PNG
    try:
        pix = fitz.Pixmap(doc, xref)
        if smask > 0:
            mask_pix = fitz.Pixmap(doc, smask)
            pix = fitz.Pixmap(pix, mask_pix)
        if pix.n - pix.alpha >= 4:  # CMYK -> RGB
            pix = fitz.Pixmap(fitz.csRGB, pix)
        if pix.alpha:
            img = Image.frombytes("RGBA", (pix.width, pix.height), pix.samples)
            bg = Image.new("RGB", img.size, (255, 255, 255))
            bg.paste(img, mask=img.split()[3])
        else:
            mode = "RGB" if pix.n == 3 else "L"
            bg = Image.frombytes(mode, (pix.width, pix.height), pix.samples).convert("RGB")
        out_path = out_dir / f"xref_{xref:05d}.png"
        bg.save(out_path, format="PNG")
        xref_cache[xref] = str(out_path)
        return str(out_path)
    except Exception:
        # Last resort: Pillow decode of raw bytes
        try:
            with Image.open(io.BytesIO(raw_bytes)) as im:
                out_path = out_dir / f"xref_{xref:05d}.png"
                im.convert("RGB").save(out_path, format="PNG")
                xref_cache[xref] = str(out_path)
                return str(out_path)
        except Exception:
            return None


def _is_mostly_white(crop_rgb: np.ndarray) -> bool:
    """Return True if a cropped slot is effectively blank white paper."""
    if crop_rgb.size == 0:
        return True
    non_white = np.mean(np.min(crop_rgb, axis=2) < 240)
    return float(non_white) < 0.015


def _crop_cards_from_flattened_sheet(
    sheet_rgb: Image.Image,
    out_dir: Path,
    page_num: int,
) -> list[str]:
    """Detect and crop individual cards from a flattened multi-card sheet image."""
    arr = np.asarray(sheet_rgb, dtype=np.uint8)
    page_h, page_w = arr.shape[:2]
    page_area = float(page_w * page_h)

    gray = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)
    mask = (gray < 245).astype(np.uint8) * 255

    # Clean tiny dust/speckles
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)

    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    card_boxes: list[tuple[float, float, float, float, object]] = []
    large_block: Optional[tuple[int, int, int, int]] = None

    for cnt in contours:
        x, y, w, h = cv2.boundingRect(cnt)
        area = float(w * h)
        if w < MIN_CARD_PX or h < MIN_CARD_PX:
            continue
        frac = area / page_area
        if 0.03 <= frac <= 0.25 and _is_card_aspect(w, h):
            card_boxes.append((float(x), float(y), float(x + w), float(y + h), (x, y, w, h)))
        elif frac > 0.45:
            # Possibly a zero-gap 3x3 card grid block
            if large_block is None or area > large_block[2] * large_block[3]:
                large_block = (x, y, w, h)

    extracted: list[str] = []

    if len(card_boxes) >= 2:
        ordered = _sort_reading_order(card_boxes)
        for idx, (_x0, _y0, _x1, _y1, payload) in enumerate(ordered, start=1):
            x, y, w, h = payload  # type: ignore[misc]
            crop_arr = arr[y : y + h, x : x + w]
            if _is_mostly_white(crop_arr):
                continue
            crop_img = Image.fromarray(crop_arr, mode="RGB")
            if w > h:
                crop_img = crop_img.rotate(-90, expand=True)
            out_path = out_dir / f"p{page_num:03d}_card_{idx:02d}.png"
            crop_img.save(out_path, format="PNG")
            extracted.append(str(out_path))
        return extracted

    # Zero-gap 3x3 grid fallback (common in MTGPrint / ProxyPrint flattened PDFs)
    if large_block is not None:
        bx, by, bw, bh = large_block
        block_ratio = bw / float(bh)
        # Standard 3x3 card grid has ratio ~ (3*63)/(3*88) = 0.716
        if 0.62 <= block_ratio <= 0.82:
            cell_w = bw / 3.0
            cell_h = bh / 3.0
            idx = 0
            for r in range(3):
                for c in range(3):
                    x0 = int(round(bx + c * cell_w))
                    y0 = int(round(by + r * cell_h))
                    x1 = int(round(bx + (c + 1) * cell_w))
                    y1 = int(round(by + (r + 1) * cell_h))
                    crop_arr = arr[y0:y1, x0:x1]
                    if _is_mostly_white(crop_arr):
                        continue
                    idx += 1
                    out_path = out_dir / f"p{page_num:03d}_grid_{idx:02d}.png"
                    Image.fromarray(crop_arr, mode="RGB").save(out_path, format="PNG")
                    extracted.append(str(out_path))
            return extracted

    return extracted


def extract_cards_from_pdf(
    pdf_path: Path | str,
    cache_root: Optional[Path | str] = None,
    progress_cb: Optional[ProgressCallback] = None,
) -> PdfImportResult:
    """Extract all cards losslessly from a multi-page proxy PDF in reading order."""
    src_path = Path(pdf_path)
    if not src_path.is_file():
        raise FileNotFoundError(f"PDF file not found: {src_path}")

    # Deterministic per-PDF cache subfolder based on filename + size + mtime
    stat = src_path.stat()
    sig = hashlib.sha1(f"{src_path.name}:{stat.st_size}:{int(stat.st_mtime)}".encode("utf-8")).hexdigest()[:10]
    safe_stem = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in src_path.stem)[:40]
    base_cache = Path(cache_root) if cache_root else (get_app_base_dir() / "imported_pdfs")
    out_dir = base_cache / f"{safe_stem}_{sig}"
    out_dir.mkdir(parents=True, exist_ok=True)

    card_paths: list[str] = []
    xref_cache: dict[int, str] = {}
    flattened_pages = 0

    with fitz.open(str(src_path)) as doc:
        total_pages = len(doc)
        for page_idx in range(total_pages):
            if progress_cb:
                progress_cb(page_idx, total_pages, f"Importing page {page_idx + 1}/{total_pages} from {src_path.name}...")

            page = doc[page_idx]
            page_w_pt = float(page.rect.width)
            page_h_pt = float(page.rect.height)
            page_area_pt = max(1.0, page_w_pt * page_h_pt)
            is_single_card_page = page_w_pt <= 324.0 and page_h_pt <= 396.0  # <= 4.5 x 5.5 in

            infos = page.get_image_info(xrefs=True)
            embedded_cards: list[tuple[float, float, float, float, object]] = []
            full_page_xref: Optional[int] = None

            for info in infos:
                xref = int(info.get("xref", 0) or 0)
                if xref <= 0:
                    continue
                img_w = int(info.get("width", 0) or 0)
                img_h = int(info.get("height", 0) or 0)
                if img_w < MIN_CARD_PX or img_h < MIN_CARD_PX:
                    continue

                bbox = info.get("bbox")
                if not bbox or len(bbox) != 4:
                    continue
                x0, y0, x1, y1 = [float(v) for v in bbox]
                bw = abs(x1 - x0)
                bh = abs(y1 - y0)
                bbox_area = bw * bh

                if not is_single_card_page and (bbox_area / page_area_pt) > 0.55:
                    # Likely a flattened full-page sheet image
                    full_page_xref = xref
                    continue

                if _is_card_aspect(bw, bh) or _is_card_aspect(img_w, img_h):
                    embedded_cards.append((x0, y0, x1, y1, xref))

            if embedded_cards:
                ordered = _sort_reading_order(embedded_cards)
                for _x0, _y0, _x1, _y1, xref_val in ordered:
                    extracted = _extract_xref_lossless(doc, int(xref_val), out_dir, xref_cache)
                    if extracted:
                        card_paths.append(extracted)
                continue

            # Fallback: Flattened sheet page (extract native image if available, else render at 600 DPI)
            flattened_pages += 1
            sheet_img: Optional[Image.Image] = None
            if full_page_xref is not None:
                raw_info = doc.extract_image(full_page_xref)
                if raw_info and raw_info.get("image"):
                    try:
                        with Image.open(io.BytesIO(raw_info["image"])) as im:
                            sheet_img = im.convert("RGB")
                    except Exception:
                        sheet_img = None

            if sheet_img is None:
                mat = fitz.Matrix(600.0 / 72.0, 600.0 / 72.0)
                pix = page.get_pixmap(matrix=mat, colorspace=fitz.csRGB, alpha=False)
                sheet_img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)

            if is_single_card_page:
                out_path = out_dir / f"p{page_idx + 1:03d}_card.png"
                sheet_img.save(out_path, format="PNG")
                card_paths.append(str(out_path))
            else:
                cropped = _crop_cards_from_flattened_sheet(sheet_img, out_dir, page_idx + 1)
                card_paths.extend(cropped)

        if progress_cb:
            progress_cb(total_pages, total_pages, f"Imported {len(card_paths)} cards!")

    return PdfImportResult(
        card_paths=card_paths,
        pages_processed=total_pages,
        unique_images_extracted=len(xref_cache),
        flattened_pages_cropped=flattened_pages,
        cache_dir=out_dir,
    )
