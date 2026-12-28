# Cricut Joy Xtra 600 DPI Trading Card Proxy Studio

A Windows 11 desktop application built in Python (CustomTkinter, Pillow, PyMuPDF, OpenCV/NumPy) for printing true **600 DPI** US Letter (8.5 × 11 in) trading card proxies and cutting them on a **Cricut Joy Xtra** without Design Space's 300 DPI cap.

## Two-Stage Master Template Workflow

### Stage 1: One-Time Setup
1. Double-click **`run.bat`** to launch the app (creates `.venv` and installs dependencies automatically on first run).
2. Click **Export 7-Card Cricut SVG Template** to save `cricut_7card_master.svg`.
3. Note the exact **Width × Height** shown in the popup (default: `7.44 in × 9.41 in` for `62.7 × 87.6 mm` cards with `0.5 mm` gap).
4. Upload `cricut_7card_master.svg` into **Cricut Design Space**, verify the dimensions, set it to **Print Then Cut**, and print to **Microsoft Print to PDF** as `cricut_template.pdf`.

### Stage 2: Every Deck After That
1. Click **Load Cricut Template PDF** and select `cricut_template.pdf` (saved automatically in `config.json`).
   - The app renders the PDF at **600 DPI** (`5100 × 6600 px`), detects the 7 solid black card rectangles in reading order (Slot 1 top sideways, Slots 2–4 middle L→R, Slots 5–7 bottom L→R), and extracts a clean **Registration-Marks-Only Overlay**.
2. Click **Load Card Folder...**, **+ Add Images**, or drag-and-drop card images/folders onto the window.
3. Pick your upright **Default Card Back** (saved in `config.json`).
4. Review your deck in the live **Front View / Back View** preview:
   - Click any card to inspect it **upright** and optionally click **Assign Custom Back...** for double-sided cards (badged `DFC`).
   - Right-click any card on the sheet for quick actions (duplicate, reorder, bleed override, clear slot, remove).
5. Verify **Back-Page Alignment** (default: **No-Rotate Reload / Top-to-Bottom Short-Edge Flip**, or toggle **Book Flip / Left-to-Right Long-Edge**), plus optional **Back X/Y Offset (mm)** and **Back Bleed Expand (mm)**.
6. Click **Generate 600 DPI PDFs** to export lossless `fronts_600dpi.pdf` and `backs_600dpi.pdf` (and optional 600 DPI PNGs).
7. Print directly from Windows at **100% / Actual Size**, reload sheets without rotating (for default short-edge mode) to print backs, then cut on your Cricut Joy Xtra using **"I've Already Printed."**

## Project Structure

- `main.py` — Application entry point
- `run.bat` — Windows 11 one-click launcher
- `requirements.txt` — Python dependencies
- `src/config.py` — Persistent `config.json` settings
- `src/models.py` — Data structures for slots and deck cards
- `src/svg_generator.py` — 7-card sharp-corner Master SVG generator
- `src/template_detector.py` — 600 DPI PDF renderer, 7-box OpenCV detector, and marks-only overlay extractor
- `src/card_processor.py` — Auto-bleed trim (MPC > 0.725 ratio), LANCZOS scaling, and back-page alignment math
- `src/pdf_exporter.py` — 600 DPI sheet compositing and lossless US Letter PDF/PNG export
- `src/preview_renderer.py` — Fast interactive Front/Back sheet preview with hit-testing and DFC/TRIM badges
- `src/gui.py` — CustomTkinter desktop UI
