"""CustomTkinter Windows 11 Desktop GUI for Cricut Joy Xtra 600 DPI Proxy Studio.

Features:
  - Proxxied-style smooth-scrolling virtualized multi-sheet preview canvas (lazy-renders
    only visible sheets with LRU caching for 60 FPS scrolling on 100+ card Commander decks).
  - Independent 7-slot DeckSheets supporting partial sheets, per-sheet FOIL star marking,
    multi-select (Ctrl+Click) card pairing into existing sheets, and one-click Move to New / FOIL Sheet.
  - Lightweight native Tk upright deck list with O(1) instant selection highlighting.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import tkinter as tk
from collections import OrderedDict
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog
from typing import Optional

import customtkinter as ctk
from PIL import Image, ImageTk

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD

    _HAS_DND = True
except ImportError:
    DND_FILES = None
    TkinterDnD = None
    _HAS_DND = False

from .card_processor import get_upright_dimensions, load_upright_rgb, will_card_be_trimmed
from .config import AppConfig, get_app_base_dir
from .deck_manager import DeckManager, SlotCoord
from .models import CARDS_PER_SHEET, BleedMode, CardItem, DeckSheet
from .pdf_exporter import ExportResult, export_sheets_pdfs
from .pdf_importer import PdfImportResult, extract_cards_from_pdf
from .preview_renderer import PreviewHitbox, PreviewSide, ThumbnailCache, render_sheet_preview
from .svg_generator import generate_master_svg
from .template_detector import LoadedTemplate, load_cricut_template

SUPPORTED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}

# Virtualized continuous-scroll sheet layout constants
SHEET_TOP_PAD = 14
SHEET_HEADER_H = 34
SHEET_GAP = 24
MAX_CACHED_SHEET_PHOTOS = 24


def _natural_sort_key(path: Path) -> list[object]:
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", path.name)]


def open_folder_in_explorer(folder: Path | str) -> None:
    """Open a folder in Windows Explorer (with Linux/macOS fallback)."""
    path = Path(folder)
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform.startswith("win"):
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


class SvgSettingsDialog(ctk.CTkToplevel):
    """Modal dialog for customizing Master SVG card size and gap (mm)."""

    def __init__(self, parent: "ProxyStudioApp") -> None:
        super().__init__(parent)
        self.parent_app = parent
        self.title("SVG & Card Geometry Settings")
        self.geometry("400x280")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        frame = ctk.CTkFrame(self, fg_color="transparent")
        frame.pack(fill="both", expand=True, padx=20, pady=20)

        ctk.CTkLabel(
            frame,
            text="Master SVG Card Dimensions (mm)",
            font=ctk.CTkFont(size=15, weight="bold"),
        ).pack(anchor="w", pady=(0, 12))

        grid = ctk.CTkFrame(frame, fg_color="transparent")
        grid.pack(fill="x", pady=4)
        grid.columnconfigure(1, weight=1)

        ctk.CTkLabel(grid, text="Card Width (mm):").grid(row=0, column=0, sticky="w", pady=6)
        self.var_w = tk.StringVar(value=f"{parent.config.card_width_mm:.2f}")
        ctk.CTkEntry(grid, textvariable=self.var_w, width=120).grid(row=0, column=1, sticky="e", pady=6)

        ctk.CTkLabel(grid, text="Card Height (mm):").grid(row=1, column=0, sticky="w", pady=6)
        self.var_h = tk.StringVar(value=f"{parent.config.card_height_mm:.2f}")
        ctk.CTkEntry(grid, textvariable=self.var_h, width=120).grid(row=1, column=1, sticky="e", pady=6)

        ctk.CTkLabel(grid, text="Gap Between Cards (mm):").grid(row=2, column=0, sticky="w", pady=6)
        self.var_gap = tk.StringVar(value=f"{parent.config.card_gap_mm:.2f}")
        ctk.CTkEntry(grid, textvariable=self.var_gap, width=120).grid(row=2, column=1, sticky="e", pady=6)

        ctk.CTkLabel(
            frame,
            text="Default: 62.70 x 87.60 mm with 0.40 mm gap (6-card 2x3 = 7.44 x 6.91 in).",
            font=ctk.CTkFont(size=11),
            text_color=("gray40", "gray65"),
        ).pack(anchor="w", pady=(8, 12))

        btns = ctk.CTkFrame(frame, fg_color="transparent")
        btns.pack(fill="x", side="bottom")
        ctk.CTkButton(btns, text="Reset Defaults", fg_color="gray40", command=self._reset).pack(side="left")
        ctk.CTkButton(btns, text="Save", command=self._save).pack(side="right")

    def _reset(self) -> None:
        self.var_w.set("62.70")
        self.var_h.set("87.60")
        self.var_gap.set("0.40")

    def _save(self) -> None:
        try:
            w = float(self.var_w.get())
            h = float(self.var_h.get())
            gap = float(self.var_gap.get())
            if w <= 10 or h <= 10 or gap < 0:
                raise ValueError("Dimensions must be positive (and gap >= 0).")
        except ValueError as exc:
            messagebox.showerror("Invalid Dimensions", str(exc), parent=self)
            return

        self.parent_app.config.card_width_mm = w
        self.parent_app.config.card_height_mm = h
        self.parent_app.config.card_gap_mm = gap
        self.parent_app.config.save()
        self.parent_app.invalidate_all_sheet_previews()
        self.parent_app.refresh_scroll_viewport()
        self.destroy()


_BaseApp = (ctk.CTk, TkinterDnD.DnDWrapper) if _HAS_DND else (ctk.CTk,)


class ProxyStudioApp(*_BaseApp):  # type: ignore[misc]
    """Main desktop application window."""

    def __init__(self) -> None:
        super().__init__()
        if _HAS_DND and TkinterDnD is not None:
            try:
                self.TkdndVersion = TkinterDnD._require(self)
                self.drop_target_register(DND_FILES)
                self.dnd_bind("<<Drop>>", self._on_files_dropped)
            except Exception:
                pass
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.config = AppConfig.load()
        self.title("Cricut Joy Xtra 600 DPI Proxy Studio")
        self.geometry(self.config.window_geometry or "1480x920")
        self.minsize(1200, 740)

        self.template: Optional[LoadedTemplate] = None
        self.deck = DeckManager()
        self.preview_side: PreviewSide = "front"
        self.selected_coords: set[SlotCoord] = set()
        self.primary_coord: Optional[SlotCoord] = None
        self.multi_select_mode: bool = False
        self.thumb_cache = ThumbnailCache()
        self._is_exporting = False

        # Virtualized smooth-scrolling canvas state
        self._sheet_h: int = 680
        self._sheet_w: int = int(round(680 * (8.5 / 11.0)))
        self._sheet_origin_x: int = 20
        self._rendered_canvas_sheets: set[int] = set()
        # LRU cache: sheet_uid -> (cache_key, PhotoImage, hitboxes)
        self._sheet_photo_cache: OrderedDict[str, tuple[tuple, ImageTk.PhotoImage, list[PreviewHitbox]]] = OrderedDict()
        self._visible_hitboxes: dict[int, list[PreviewHitbox]] = {}
        self._header_buttons: dict[int, tuple[tuple[int, int, int, int], Optional[tuple[int, int, int, int]]]] = {}
        self._resize_after_id: Optional[str] = None
        self._scroll_render_after_id: Optional[str] = None

        # Image & lightweight row caches
        self._default_back_ctk_img: Optional[ctk.CTkImage] = None
        self._insp_front_photo: Optional[ImageTk.PhotoImage] = None
        self._insp_back_photo: Optional[ImageTk.PhotoImage] = None
        self._mini_thumb_cache: dict[str, ImageTk.PhotoImage] = {}
        self._list_rows: dict[SlotCoord, tuple[tk.Frame, tk.Label, tk.Label, tk.Button, tk.Button]] = {}

        self._build_ui()
        self._sync_settings_to_ui()
        self._update_default_back_thumb()
        self._refresh_all()

        # Keyboard shortcuts
        self.bind("<Control-Up>", lambda _e: self._on_move_selected(-1))
        self.bind("<Control-Down>", lambda _e: self._on_move_selected(1))
        self.bind("<Escape>", lambda _e: self._on_clear_selection())
        self.bind("<Delete>", self._on_delete_key)

        self.protocol("WM_DELETE_WINDOW", self._on_close)

        if self.config.template_pdf_path and Path(self.config.template_pdf_path).is_file():
            self._load_template_async(self.config.template_pdf_path, silent_error=True)

    # ------------------------------------------------------------------ UI Construction
    def _build_ui(self) -> None:
        self.grid_rowconfigure(1, weight=1)
        self.grid_columnconfigure(0, weight=0)  # Left sidebar
        self.grid_columnconfigure(1, weight=1)  # Center smooth-scroll preview
        self.grid_columnconfigure(2, weight=0)  # Right inspector & export

        self._build_topbar()
        self._build_left_sidebar()
        self._build_center_preview()
        self._build_right_panel()

    def _build_topbar(self) -> None:
        bar = ctk.CTkFrame(self, height=56, corner_radius=0)
        bar.grid(row=0, column=0, columnspan=3, sticky="ew")
        bar.grid_columnconfigure(1, weight=1)

        title_box = ctk.CTkFrame(bar, fg_color="transparent")
        title_box.grid(row=0, column=0, padx=16, pady=8, sticky="w")
        ctk.CTkLabel(
            title_box,
            text="Cricut Joy Xtra 600 DPI Proxy Studio",
            font=ctk.CTkFont(size=17, weight="bold"),
        ).pack(side="left")

        status_box = ctk.CTkFrame(bar, fg_color="transparent")
        status_box.grid(row=0, column=1, padx=8, pady=8, sticky="w")

        self.lbl_template_status = ctk.CTkLabel(
            status_box,
            text="No Template PDF Loaded",
            fg_color=("#d97706", "#92400e"),
            text_color="white",
            corner_radius=6,
            padx=10,
            pady=4,
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        self.lbl_template_status.pack(side="left", padx=(4, 8))

        self.lbl_trim_count = ctk.CTkLabel(
            status_box,
            text="Auto-Trimmed: 0",
            fg_color=("#0f766e", "#115e59"),
            text_color="white",
            corner_radius=6,
            padx=10,
            pady=4,
            font=ctk.CTkFont(size=12),
        )
        self.lbl_trim_count.pack(side="left", padx=(0, 8))

        self.lbl_foil_count = ctk.CTkLabel(
            status_box,
            text="Foil Sheets: 0",
            fg_color=("gray45", "gray30"),
            text_color="white",
            corner_radius=6,
            padx=10,
            pady=4,
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        self.lbl_foil_count.pack(side="left")

        btn_box = ctk.CTkFrame(bar, fg_color="transparent")
        btn_box.grid(row=0, column=2, padx=16, pady=8, sticky="e")

        ctk.CTkButton(
            btn_box,
            text="Export 6-Card Cricut SVG Template",
            fg_color="#2563eb",
            hover_color="#1d4ed8",
            command=self._on_export_master_svg,
        ).pack(side="left", padx=4)

        ctk.CTkButton(
            btn_box,
            text="Load Cricut Template PDF",
            fg_color="#059669",
            hover_color="#047857",
            command=self._on_pick_template_pdf,
        ).pack(side="left", padx=4)

        ctk.CTkButton(
            btn_box,
            text="SVG Size...",
            width=84,
            fg_color="gray35",
            hover_color="gray28",
            command=lambda: SvgSettingsDialog(self),
        ).pack(side="left", padx=(4, 0))

    def _build_left_sidebar(self) -> None:
        left = ctk.CTkFrame(self, width=305, corner_radius=0)
        left.grid(row=1, column=0, sticky="nsew", padx=(0, 2), pady=(2, 0))
        left.grid_propagate(False)
        left.grid_rowconfigure(3, weight=1)
        left.grid_columnconfigure(0, weight=1)

        # Deck action buttons
        deck_ctrl = ctk.CTkFrame(left, fg_color="transparent")
        deck_ctrl.grid(row=0, column=0, sticky="ew", padx=12, pady=(10, 6))
        deck_ctrl.grid_columnconfigure((0, 1), weight=1)

        ctk.CTkButton(
            deck_ctrl, text="Load Card Folder...", command=self._on_load_folder
        ).grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 5))

        self.btn_import_pdf = ctk.CTkButton(
            deck_ctrl,
            text="Import Cards from PDF...",
            fg_color="#7c3aed",
            hover_color="#6d28d9",
            command=self._on_import_cards_pdf,
        )
        self.btn_import_pdf.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 5))

        ctk.CTkButton(
            deck_ctrl, text="+ Add Images", height=28, fg_color="gray32", command=self._on_add_images
        ).grid(row=2, column=0, sticky="ew", padx=(0, 3), pady=(0, 5))

        ctk.CTkButton(
            deck_ctrl, text="+ New Sheet", height=28, fg_color="gray32", command=lambda: self._on_add_sheet(False)
        ).grid(row=2, column=1, sticky="ew", padx=(3, 0), pady=(0, 5))

        ctk.CTkButton(
            deck_ctrl,
            text="+ New FOIL Sheet ★",
            height=28,
            fg_color="#a16207",
            hover_color="#ca8a04",
            command=lambda: self._on_add_sheet(True),
        ).grid(row=3, column=0, columnspan=2, sticky="ew")

        # Default Card Back panel
        back_box = ctk.CTkFrame(left, corner_radius=8)
        back_box.grid(row=1, column=0, sticky="ew", padx=12, pady=6)
        back_box.grid_columnconfigure(1, weight=1)

        self.lbl_default_back_thumb = ctk.CTkLabel(
            back_box, text="No\nBack", width=44, height=60, fg_color="gray22", corner_radius=4
        )
        self.lbl_default_back_thumb.grid(row=0, column=0, rowspan=2, padx=8, pady=6)

        ctk.CTkLabel(
            back_box, text="Default Upright Card Back", font=ctk.CTkFont(size=12, weight="bold")
        ).grid(row=0, column=1, sticky="sw", padx=(0, 8), pady=(6, 0))

        self.lbl_default_back_name = ctk.CTkLabel(
            back_box, text="Not selected", font=ctk.CTkFont(size=11), text_color="gray70", anchor="w"
        )
        self.lbl_default_back_name.grid(row=1, column=1, sticky="nw", padx=(0, 8))

        ctk.CTkButton(
            back_box, text="Pick Default Back...", height=24, fg_color="gray35", command=self._on_pick_default_back
        ).grid(row=2, column=0, columnspan=2, sticky="ew", padx=8, pady=(0, 6))

        # Deck List Header
        hdr = ctk.CTkFrame(left, fg_color="transparent")
        hdr.grid(row=2, column=0, sticky="ew", padx=12, pady=(4, 2))
        self.lbl_deck_summary = ctk.CTkLabel(
            hdr, text="Deck: 0 cards", font=ctk.CTkFont(size=12, weight="bold")
        )
        self.lbl_deck_summary.pack(side="left")

        ctk.CTkButton(
            hdr,
            text="Clear All",
            width=64,
            height=22,
            fg_color="#7f1d1d",
            hover_color="#991b1b",
            command=self._on_clear_deck,
        ).pack(side="right")

        # Scrollable Upright Card List (lightweight native Tk rows)
        self.card_list_frame = ctk.CTkScrollableFrame(left, corner_radius=8)
        self.card_list_frame.grid(row=3, column=0, sticky="nsew", padx=12, pady=(2, 10))
        self.card_list_frame.grid_columnconfigure(0, weight=1)

    def _build_center_preview(self) -> None:
        center = ctk.CTkFrame(self, fg_color="transparent")
        center.grid(row=1, column=1, sticky="nsew", padx=8, pady=8)
        center.grid_rowconfigure(1, weight=1)
        center.grid_columnconfigure(0, weight=1)

        # Top Action & Multi-Select Bar above Smooth-Scroll Canvas
        nav = ctk.CTkFrame(center, height=44)
        nav.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        nav.grid_columnconfigure(1, weight=1)

        left_nav = ctk.CTkFrame(nav, fg_color="transparent")
        left_nav.grid(row=0, column=0, padx=8, pady=6, sticky="w")

        self.lbl_sheet_info = ctk.CTkLabel(
            left_nav, text="1 Sheet", font=ctk.CTkFont(size=13, weight="bold")
        )
        self.lbl_sheet_info.pack(side="left", padx=(4, 8))

        self.btn_multi_mode = ctk.CTkButton(
            left_nav,
            text="☐ Multi-Select",
            width=104,
            height=28,
            fg_color="gray32",
            hover_color="#0284c7",
            command=self._on_toggle_multi_select_mode,
        )
        self.btn_multi_mode.pack(side="left", padx=(0, 6))

        self.lbl_sel_info = ctk.CTkLabel(
            left_nav,
            text="0 sel",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color="gray70",
        )
        self.lbl_sel_info.pack(side="left", padx=(0, 6))

        self.btn_to_new_sheet = ctk.CTkButton(
            left_nav,
            text="→ New Sheet",
            width=90,
            height=28,
            fg_color="#2563eb",
            hover_color="#1d4ed8",
            command=lambda: self._on_move_selected_to_new_sheet(is_foil=False),
        )
        self.btn_to_new_sheet.pack(side="left", padx=2)

        self.btn_to_foil_sheet = ctk.CTkButton(
            left_nav,
            text="★ FOIL Sheet",
            width=98,
            height=28,
            fg_color="#ca8a04",
            hover_color="#a16207",
            command=lambda: self._on_move_selected_to_new_sheet(is_foil=True),
        )
        self.btn_to_foil_sheet.pack(side="left", padx=2)

        self.btn_pair_sheet = ctk.CTkButton(
            left_nav,
            text="→ Sheet #...",
            width=86,
            height=28,
            fg_color="gray32",
            hover_color="gray24",
            command=self._on_pair_selected_to_sheet,
        )
        self.btn_pair_sheet.pack(side="left", padx=2)

        self.btn_delete_selected = ctk.CTkButton(
            left_nav,
            text="Delete Selected",
            width=106,
            height=28,
            fg_color="#991b1b",
            hover_color="#b91c1c",
            command=self._on_remove_selected,
        )
        self.btn_delete_selected.pack(side="left", padx=(4, 2))

        self.btn_clear_sel = ctk.CTkButton(
            left_nav,
            text="✕",
            width=26,
            height=28,
            fg_color="gray32",
            hover_color="gray24",
            command=self._on_clear_selection,
        )
        self.btn_clear_sel.pack(side="left", padx=(2, 0))

        self.seg_side = ctk.CTkSegmentedButton(
            nav,
            values=["Front View", "Back View"],
            command=self._on_toggle_side,
        )
        self.seg_side.set("Front View")
        self.seg_side.grid(row=0, column=2, padx=10, pady=6, sticky="e")

        # Virtualized Smooth-Scrolling Continuous Sheet Canvas
        canvas_wrap = ctk.CTkFrame(center, corner_radius=10, fg_color="#141418")
        canvas_wrap.grid(row=1, column=0, sticky="nsew")
        canvas_wrap.grid_rowconfigure(0, weight=1)
        canvas_wrap.grid_columnconfigure(0, weight=1)

        self.preview_canvas = tk.Canvas(
            canvas_wrap,
            bg="#141418",
            highlightthickness=0,
            yscrollincrement=20,
            cursor="hand2",
        )
        self.preview_canvas.grid(row=0, column=0, sticky="nsew", padx=(8, 0), pady=8)

        self.preview_scrollbar = ctk.CTkScrollbar(
            canvas_wrap,
            orientation="vertical",
            command=self._on_scrollbar_move,
        )
        self.preview_scrollbar.grid(row=0, column=1, sticky="ns", padx=(4, 6), pady=8)
        self.preview_canvas.configure(yscrollcommand=self._on_canvas_yscroll_set)

        self.preview_canvas.bind("<Button-1>", self._on_canvas_left_click)
        self.preview_canvas.bind("<Button-3>", self._on_canvas_right_click)
        self.preview_canvas.bind("<Configure>", self._on_canvas_resize)
        self.preview_canvas.bind("<MouseWheel>", self._on_canvas_mousewheel)
        self.preview_canvas.bind("<Button-4>", lambda _e: self._smooth_scroll_units(-3))
        self.preview_canvas.bind("<Button-5>", lambda _e: self._smooth_scroll_units(3))

        # Context menu for right-clicking a card
        self.slot_menu = tk.Menu(self, tearoff=0)
        self.slot_menu.add_command(
            label="Move Selected → Own New Sheet",
            command=lambda: self._on_move_selected_to_new_sheet(is_foil=False),
        )
        self.slot_menu.add_command(
            label="Move Selected → New FOIL Sheet ★",
            command=lambda: self._on_move_selected_to_new_sheet(is_foil=True),
        )
        self.slot_menu.add_command(
            label="Pair Selected → Existing Sheet #...",
            command=self._on_pair_selected_to_sheet,
        )
        self.slot_menu.add_separator()
        self.slot_menu.add_command(label="Use Default Back", command=self._on_use_default_back)
        self.slot_menu.add_command(label="Assign Custom Back...", command=self._on_assign_custom_back)
        self.slot_menu.add_separator()
        self.slot_menu.add_command(label="Bleed: Auto (Global)", command=lambda: self._set_selected_bleed("auto"))
        self.slot_menu.add_command(label="Bleed: Force Trim", command=lambda: self._set_selected_bleed("force_trim"))
        self.slot_menu.add_command(label="Bleed: No Trim", command=lambda: self._set_selected_bleed("no_trim"))
        self.slot_menu.add_separator()
        self.slot_menu.add_command(label="Duplicate Card", command=self._on_duplicate_selected)
        self.slot_menu.add_command(label="Move Earlier (Ctrl+↑)", command=lambda: self._on_move_selected(-1))
        self.slot_menu.add_command(label="Move Later (Ctrl+↓)", command=lambda: self._on_move_selected(1))
        self.slot_menu.add_separator()
        self.slot_menu.add_command(label="Remove Selected Card(s)", command=self._on_remove_selected)

        ctk.CTkLabel(
            center,
            text="Scroll smoothly through all sheets • Click to select • Ctrl+Click to multi-select cards & pair them onto any sheet or FOIL sheet.",
            font=ctk.CTkFont(size=11),
            text_color="gray65",
        ).grid(row=2, column=0, pady=(4, 0))

    def _build_right_panel(self) -> None:
        right = ctk.CTkScrollableFrame(self, width=340, corner_radius=0)
        right.grid(row=1, column=2, sticky="nsew", padx=(2, 0), pady=(2, 0))
        right.grid_columnconfigure(0, weight=1)

        # ---- Section A: Selected Card Inspector (Always Upright) ----
        insp = ctk.CTkFrame(right, corner_radius=8)
        insp.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 8))
        insp.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            insp, text="Selected Card Inspector (Upright)", font=ctk.CTkFont(size=14, weight="bold")
        ).grid(row=0, column=0, sticky="w", padx=10, pady=(10, 4))

        self.lbl_insp_title = ctk.CTkLabel(
            insp, text="Click any card in the preview or list", font=ctk.CTkFont(size=12), text_color="gray70"
        )
        self.lbl_insp_title.grid(row=1, column=0, sticky="w", padx=10)

        thumbs = ctk.CTkFrame(insp, fg_color="transparent")
        thumbs.grid(row=2, column=0, sticky="ew", padx=10, pady=8)
        thumbs.grid_columnconfigure((0, 1), weight=1)

        f_col = ctk.CTkFrame(thumbs, fg_color="transparent")
        f_col.grid(row=0, column=0, padx=4)
        ctk.CTkLabel(f_col, text="Front", font=ctk.CTkFont(size=11, weight="bold")).pack()
        f_box = tk.Frame(f_col, width=115, height=160, bg="#26262b", bd=0, highlightthickness=1, highlightbackground="#3f3f46")
        f_box.pack(pady=(2, 0))
        f_box.pack_propagate(False)
        self.lbl_insp_front = tk.Label(f_box, text="—", bg="#26262b", fg="#9ca3af", bd=0)
        self.lbl_insp_front.pack(fill="both", expand=True)

        b_col = ctk.CTkFrame(thumbs, fg_color="transparent")
        b_col.grid(row=0, column=1, padx=4)
        self.lbl_insp_back_hdr = ctk.CTkLabel(
            b_col, text="Back (Default)", font=ctk.CTkFont(size=11, weight="bold")
        )
        self.lbl_insp_back_hdr.pack()
        b_box = tk.Frame(b_col, width=115, height=160, bg="#26262b", bd=0, highlightthickness=1, highlightbackground="#3f3f46")
        b_box.pack(pady=(2, 0))
        b_box.pack_propagate(False)
        self.lbl_insp_back = tk.Label(b_box, text="—", bg="#26262b", fg="#9ca3af", bd=0)
        self.lbl_insp_back.pack(fill="both", expand=True)

        self.lbl_insp_meta = ctk.CTkLabel(
            insp, text="", font=ctk.CTkFont(size=11), text_color="gray70", justify="left"
        )
        self.lbl_insp_meta.grid(row=3, column=0, sticky="w", padx=10, pady=(0, 6))

        dfc_row = ctk.CTkFrame(insp, fg_color="transparent")
        dfc_row.grid(row=4, column=0, sticky="ew", padx=10, pady=(0, 6))
        dfc_row.grid_columnconfigure((0, 1), weight=1)

        ctk.CTkButton(
            dfc_row, text="Use Default Back", height=28, fg_color="gray35", command=self._on_use_default_back
        ).grid(row=0, column=0, sticky="ew", padx=(0, 3))

        ctk.CTkButton(
            dfc_row,
            text="Assign Custom Back...",
            height=28,
            fg_color="#a21caf",
            hover_color="#86198f",
            command=self._on_assign_custom_back,
        ).grid(row=0, column=1, sticky="ew", padx=(3, 0))

        bleed_row = ctk.CTkFrame(insp, fg_color="transparent")
        bleed_row.grid(row=5, column=0, sticky="ew", padx=10, pady=(2, 6))
        ctk.CTkLabel(bleed_row, text="Card Bleed:", font=ctk.CTkFont(size=12)).pack(side="left")
        self.seg_card_bleed = ctk.CTkSegmentedButton(
            bleed_row, values=["Auto", "Force Trim", "No Trim"], command=self._on_card_bleed_changed
        )
        self.seg_card_bleed.set("Auto")
        self.seg_card_bleed.pack(side="right")

        act_row = ctk.CTkFrame(insp, fg_color="transparent")
        act_row.grid(row=6, column=0, sticky="ew", padx=10, pady=(2, 10))
        act_row.grid_columnconfigure((0, 1, 2, 3), weight=1)
        ctk.CTkButton(
            act_row, text="+1 Copy", height=26, fg_color="gray32", command=self._on_duplicate_selected
        ).grid(row=0, column=0, sticky="ew", padx=2)
        ctk.CTkButton(
            act_row, text="↑", width=36, height=26, fg_color="gray32", command=lambda: self._on_move_selected(-1)
        ).grid(row=0, column=1, sticky="ew", padx=2)
        ctk.CTkButton(
            act_row, text="↓", width=36, height=26, fg_color="gray32", command=lambda: self._on_move_selected(1)
        ).grid(row=0, column=2, sticky="ew", padx=2)
        ctk.CTkButton(
            act_row,
            text="Remove",
            height=26,
            fg_color="#991b1b",
            hover_color="#b91c1c",
            command=self._on_remove_selected,
        ).grid(row=0, column=3, sticky="ew", padx=2)

        # ---- Section B: Back Alignment & Auto-Bleed Settings ----
        align = ctk.CTkFrame(right, corner_radius=8)
        align.grid(row=1, column=0, sticky="ew", padx=10, pady=6)
        align.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            align, text="Back-Page Alignment & Bleed", font=ctk.CTkFont(size=14, weight="bold")
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=10, pady=(10, 6))

        self.var_flip_mode = tk.StringVar(value="short_edge")
        ctk.CTkRadioButton(
            align,
            text="No-Rotate Reload (Top-to-Bottom Flip)",
            variable=self.var_flip_mode,
            value="short_edge",
            command=self._on_settings_changed,
        ).grid(row=1, column=0, columnspan=2, sticky="w", padx=10, pady=2)

        ctk.CTkRadioButton(
            align,
            text="Book Flip (Left-to-Right Long-Edge)",
            variable=self.var_flip_mode,
            value="long_edge",
            command=self._on_settings_changed,
        ).grid(row=2, column=0, columnspan=2, sticky="w", padx=10, pady=(2, 8))

        ctk.CTkLabel(align, text="Back X Offset (mm):").grid(row=3, column=0, sticky="w", padx=10, pady=3)
        self.var_nudge_x = tk.StringVar(value="0.0")
        ent_nx = ctk.CTkEntry(align, textvariable=self.var_nudge_x, width=90)
        ent_nx.grid(row=3, column=1, sticky="e", padx=10, pady=3)
        ent_nx.bind("<FocusOut>", lambda _e: self._on_settings_changed())
        ent_nx.bind("<Return>", lambda _e: self._on_settings_changed())

        ctk.CTkLabel(align, text="Back Y Offset (mm):").grid(row=4, column=0, sticky="w", padx=10, pady=3)
        self.var_nudge_y = tk.StringVar(value="0.0")
        ent_ny = ctk.CTkEntry(align, textvariable=self.var_nudge_y, width=90)
        ent_ny.grid(row=4, column=1, sticky="e", padx=10, pady=3)
        ent_ny.bind("<FocusOut>", lambda _e: self._on_settings_changed())
        ent_ny.bind("<Return>", lambda _e: self._on_settings_changed())

        self.var_back_bleed_enabled = tk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            align,
            text="Enable Back-Side Bleed",
            variable=self.var_back_bleed_enabled,
            command=self._on_settings_changed,
        ).grid(row=5, column=0, columnspan=2, sticky="w", padx=10, pady=(8, 2))

        ctk.CTkLabel(align, text="Back Bleed (mm):").grid(row=6, column=0, sticky="w", padx=10, pady=3)
        self.var_back_expand = tk.StringVar(value="1.0")
        ent_exp = ctk.CTkEntry(align, textvariable=self.var_back_expand, width=90)
        ent_exp.grid(row=6, column=1, sticky="e", padx=10, pady=3)
        ent_exp.bind("<FocusOut>", lambda _e: self._on_settings_changed())
        ent_exp.bind("<Return>", lambda _e: self._on_settings_changed())

        ctk.CTkLabel(align, text="Back Bleed Style:").grid(row=7, column=0, sticky="w", padx=10, pady=3)
        self.seg_back_bleed_mode = ctk.CTkSegmentedButton(
            align,
            values=["Edge Extend", "Scale"],
            command=lambda _v: self._on_settings_changed(),
        )
        self.seg_back_bleed_mode.set("Edge Extend")
        self.seg_back_bleed_mode.grid(row=7, column=1, sticky="e", padx=10, pady=3)

        self.var_reverse_backs = tk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            align,
            text="Reverse Back Pages (Last → First)",
            variable=self.var_reverse_backs,
            command=self._on_settings_changed,
        ).grid(row=8, column=0, columnspan=2, sticky="w", padx=10, pady=(8, 4))

        self.var_auto_trim = tk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            align,
            text="Auto-Trim Baked-In Bleed (MPC > 0.725)",
            variable=self.var_auto_trim,
            command=self._on_settings_changed,
        ).grid(row=9, column=0, columnspan=2, sticky="w", padx=10, pady=(6, 4))

        ctk.CTkLabel(align, text="Manual Trim Override (mm):").grid(row=10, column=0, sticky="w", padx=10, pady=(3, 10))
        self.var_manual_trim = tk.StringVar(value="0.0")
        ent_mt = ctk.CTkEntry(align, textvariable=self.var_manual_trim, width=90)
        ent_mt.grid(row=10, column=1, sticky="e", padx=10, pady=(3, 10))
        ent_mt.bind("<FocusOut>", lambda _e: self._on_settings_changed())
        ent_mt.bind("<Return>", lambda _e: self._on_settings_changed())

        # ---- Section C: 600 DPI Export ----
        exp_box = ctk.CTkFrame(right, corner_radius=8)
        exp_box.grid(row=2, column=0, sticky="ew", padx=10, pady=(6, 12))
        exp_box.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            exp_box, text="600 DPI Export (US Letter)", font=ctk.CTkFont(size=14, weight="bold")
        ).grid(row=0, column=0, sticky="w", padx=10, pady=(10, 4))

        out_row = ctk.CTkFrame(exp_box, fg_color="transparent")
        out_row.grid(row=1, column=0, sticky="ew", padx=10, pady=4)
        out_row.grid_columnconfigure(0, weight=1)

        self.var_output_dir = tk.StringVar(value="")
        ctk.CTkEntry(out_row, textvariable=self.var_output_dir, placeholder_text="Choose output folder...").grid(
            row=0, column=0, sticky="ew", padx=(0, 6)
        )
        ctk.CTkButton(out_row, text="Browse", width=68, command=self._on_pick_output_dir).grid(row=0, column=1)

        self.var_export_pngs = tk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            exp_box,
            text="Also save individual 600 DPI PNGs",
            variable=self.var_export_pngs,
            command=self._on_settings_changed,
        ).grid(row=2, column=0, sticky="w", padx=10, pady=(4, 8))

        self.btn_generate = ctk.CTkButton(
            exp_box,
            text="Generate 600 DPI PDFs",
            height=40,
            font=ctk.CTkFont(size=14, weight="bold"),
            fg_color="#16a34a",
            hover_color="#15803d",
            command=self._on_generate_pdfs,
        )
        self.btn_generate.grid(row=3, column=0, sticky="ew", padx=10, pady=(2, 6))

        self.progress_bar = ctk.CTkProgressBar(exp_box)
        self.progress_bar.set(0)
        self.progress_bar.grid(row=4, column=0, sticky="ew", padx=10, pady=(0, 4))

        self.lbl_export_status = ctk.CTkLabel(
            exp_box, text="Ready", font=ctk.CTkFont(size=11), text_color="gray70"
        )
        self.lbl_export_status.grid(row=5, column=0, sticky="w", padx=10, pady=(0, 6))

        ctk.CTkButton(
            exp_box,
            text="Open Output Folder in Explorer",
            height=28,
            fg_color="gray35",
            command=self._on_open_output_folder,
        ).grid(row=6, column=0, sticky="ew", padx=10, pady=(0, 10))

    # ------------------------------------------------------------------ Config Sync
    def _sync_settings_to_ui(self) -> None:
        self.var_flip_mode.set(self.config.flip_mode)
        self.var_nudge_x.set(f"{self.config.back_x_offset_mm:.2f}")
        self.var_nudge_y.set(f"{self.config.back_y_offset_mm:.2f}")
        self.var_back_bleed_enabled.set(bool(self.config.back_bleed_enabled))
        self.var_back_expand.set(f"{self.config.back_bleed_expand_mm:.2f}")
        self.seg_back_bleed_mode.set("Scale" if self.config.back_bleed_mode == "scale" else "Edge Extend")
        self.var_reverse_backs.set(bool(self.config.reverse_backs))
        self.var_auto_trim.set(bool(self.config.auto_trim_bleed))
        self.var_manual_trim.set(f"{self.config.manual_trim_mm:.2f}")
        self.var_export_pngs.set(bool(self.config.export_pngs))
        default_out = self.config.output_dir or str(get_app_base_dir() / "output")
        self.var_output_dir.set(default_out)
        self.config.output_dir = default_out

    def _on_settings_changed(self) -> None:
        def _safe_float(var: tk.StringVar, fallback: float) -> float:
            try:
                return float(var.get().strip())
            except ValueError:
                var.set(f"{fallback:.2f}")
                return fallback

        self.config.flip_mode = "long_edge" if self.var_flip_mode.get() == "long_edge" else "short_edge"
        self.config.back_x_offset_mm = _safe_float(self.var_nudge_x, self.config.back_x_offset_mm)
        self.config.back_y_offset_mm = _safe_float(self.var_nudge_y, self.config.back_y_offset_mm)
        self.config.back_bleed_enabled = bool(self.var_back_bleed_enabled.get())
        self.config.back_bleed_expand_mm = max(
            0.0, _safe_float(self.var_back_expand, self.config.back_bleed_expand_mm)
        )
        self.config.back_bleed_mode = "scale" if self.seg_back_bleed_mode.get() == "Scale" else "extend"
        self.config.reverse_backs = bool(self.var_reverse_backs.get())
        self.config.auto_trim_bleed = bool(self.var_auto_trim.get())
        self.config.manual_trim_mm = max(
            0.0, _safe_float(self.var_manual_trim, self.config.manual_trim_mm)
        )
        self.config.export_pngs = bool(self.var_export_pngs.get())
        self.config.save()

        self.invalidate_all_sheet_previews()
        self._update_trim_counter()
        self._update_inspector()
        self.refresh_scroll_viewport()

    # ------------------------------------------------------------------ Feature 1 & 2: SVG & Template PDF
    def _on_export_master_svg(self) -> None:
        dest = filedialog.asksaveasfilename(
            title="Save 6-Card Cricut Master SVG",
            initialfile="cricut_6card_master.svg",
            defaultextension=".svg",
            filetypes=[("SVG Files", "*.svg")],
        )
        if not dest:
            return
        try:
            res = generate_master_svg(
                output_path=dest,
                card_width_mm=self.config.card_width_mm,
                card_height_mm=self.config.card_height_mm,
                gap_mm=self.config.card_gap_mm,
            )
            messagebox.showinfo(
                "Master SVG Exported",
                f"Saved:\n{res.output_path}\n\n"
                f"SVG Page Size:      {res.page_width_in:.2f} in x {res.page_height_in:.2f} in (US Letter)\n"
                f"6-Card Group Size:  {res.width_in:.2f} in x {res.height_in:.2f} in ({res.width_mm:.2f} x {res.height_mm:.2f} mm)\n\n"
                "The 6 upright black card rectangles (2x3) are centered inside the 8.5 x 11 in page.\n"
                "Upload to Cricut Design Space, select all 6 boxes -> click Flatten,\n"
                "and print to 'Microsoft Print to PDF' (Add Bleed OFF)\n"
                "to create your reusable cricut_template.pdf.",
            )
        except Exception as exc:
            messagebox.showerror("SVG Export Failed", str(exc))

    def _on_pick_template_pdf(self) -> None:
        path = filedialog.askopenfilename(
            title="Select Cricut Template PDF (cricut_template.pdf)",
            filetypes=[("PDF Files", "*.pdf")],
        )
        if not path:
            return
        self._load_template_async(path, silent_error=False)

    def _load_template_async(self, pdf_path: str, silent_error: bool = False) -> None:
        self.lbl_template_status.configure(
            text="Detecting 6 boxes @ 600 DPI...", fg_color=("#2563eb", "#1d4ed8")
        )

        def _worker() -> None:
            try:
                loaded = load_cricut_template(pdf_path)
                self.after(0, lambda: self._on_template_loaded(loaded))
            except Exception as exc:
                self.after(0, lambda err=str(exc): self._on_template_failed(err, silent_error))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_template_loaded(self, loaded: LoadedTemplate) -> None:
        self.template = loaded
        self.config.template_pdf_path = str(loaded.pdf_path)
        self.config.save()
        self.lbl_template_status.configure(
            text=f"Template Ready: {loaded.pdf_path.name} (6 slots @ {loaded.dpi} DPI)",
            fg_color=("#15803d", "#166534"),
        )
        self.invalidate_all_sheet_previews()
        self.refresh_scroll_viewport()

    def _on_template_failed(self, err_msg: str, silent: bool) -> None:
        self.lbl_template_status.configure(
            text="No Template PDF Loaded", fg_color=("#d97706", "#92400e")
        )
        if not silent:
            messagebox.showerror("Template Detection Error", err_msg)

    # ------------------------------------------------------------------ Deck Loading & PDF Import
    def _on_load_folder(self) -> None:
        initial = self.config.last_card_dir if Path(self.config.last_card_dir).is_dir() else None
        folder = filedialog.askdirectory(title="Select Folder of Card Images", initialdir=initial)
        if not folder:
            return
        self.config.last_card_dir = folder
        self.config.save()

        files = sorted(
            [p for p in Path(folder).iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_IMAGE_EXTS],
            key=_natural_sort_key,
        )
        if not files:
            messagebox.showwarning("No Images Found", f"No supported card images found in:\n{folder}")
            return

        placed = self.deck.append_cards([CardItem(image_path=str(p)) for p in files], replace=True)
        self.primary_coord = placed[0] if placed else None
        self.selected_coords = {self.primary_coord} if self.primary_coord else set()
        self.invalidate_all_sheet_previews()
        self._refresh_all()

    def _on_add_images(self) -> None:
        initial = self.config.last_card_dir if Path(self.config.last_card_dir).is_dir() else None
        paths = filedialog.askopenfilenames(
            title="Add Card Images",
            initialdir=initial,
            filetypes=[("Image Files", "*.png *.jpg *.jpeg *.webp *.bmp *.tif *.tiff")],
        )
        if not paths:
            return
        self.config.last_card_dir = str(Path(paths[0]).parent)
        self.config.save()
        placed = self.deck.append_cards([CardItem(image_path=p) for p in paths], replace=False)
        if self.primary_coord is None and placed:
            self.primary_coord = placed[0]
            self.selected_coords = {placed[0]}
        self.invalidate_all_sheet_previews()
        self._refresh_all()

    def _on_files_dropped(self, event: tk.Event) -> None:
        raw_data = getattr(event, "data", "")
        if not raw_data:
            return
        try:
            paths = list(self.tk.splitlist(raw_data))
        except Exception:
            paths = [raw_data]

        new_cards: list[CardItem] = []
        pdf_files: list[str] = []
        for raw_p in paths:
            p = Path(raw_p)
            if p.is_dir():
                imgs = sorted(
                    [f for f in p.iterdir() if f.is_file() and f.suffix.lower() in SUPPORTED_IMAGE_EXTS],
                    key=_natural_sort_key,
                )
                new_cards.extend(CardItem(image_path=str(f)) for f in imgs)
            elif p.is_file() and p.suffix.lower() in SUPPORTED_IMAGE_EXTS:
                new_cards.append(CardItem(image_path=str(p)))
            elif p.is_file() and p.suffix.lower() == ".pdf":
                pdf_files.append(str(p))

        if new_cards:
            placed = self.deck.append_cards(new_cards, replace=False)
            if self.primary_coord is None and placed:
                self.primary_coord = placed[0]
                self.selected_coords = {placed[0]}
            self.invalidate_all_sheet_previews()
            self._refresh_all()

        if pdf_files:
            self._import_pdfs_async(pdf_files)

    def _on_import_cards_pdf(self) -> None:
        initial = self.config.last_card_dir if Path(self.config.last_card_dir).is_dir() else None
        paths = filedialog.askopenfilenames(
            title="Select Card PDF(s) to Extract Losslessly",
            initialdir=initial,
            filetypes=[("PDF Files", "*.pdf")],
        )
        if not paths:
            return
        self.config.last_card_dir = str(Path(paths[0]).parent)
        self.config.save()
        self._import_pdfs_async(list(paths))

    def _import_pdfs_async(self, pdf_paths: list[str]) -> None:
        self.btn_import_pdf.configure(state="disabled", text="Extracting PDF Cards...")
        self.progress_bar.set(0)
        self.lbl_export_status.configure(text=f"Extracting cards from {len(pdf_paths)} PDF(s)...")

        def _worker() -> None:
            all_card_paths: list[str] = []
            total_pages = 0
            unique_imgs = 0
            flattened = 0
            try:
                for file_idx, pdf_p in enumerate(pdf_paths):
                    def _cb(done: int, total: int, msg: str, fi: int = file_idx) -> None:
                        frac = (fi + (done / float(max(1, total)))) / float(max(1, len(pdf_paths)))
                        self.after(0, lambda f=frac, m=msg: self._update_export_progress(f, m))

                    res: PdfImportResult = extract_cards_from_pdf(pdf_p, progress_cb=_cb)
                    all_card_paths.extend(res.card_paths)
                    total_pages += res.pages_processed
                    unique_imgs += res.unique_images_extracted
                    flattened += res.flattened_pages_cropped

                self.after(
                    0,
                    lambda: self._on_pdf_import_complete(
                        all_card_paths, total_pages, unique_imgs, flattened
                    ),
                )
            except Exception as exc:
                self.after(0, lambda err=str(exc): self._on_pdf_import_error(err))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_pdf_import_complete(
        self, card_paths: list[str], total_pages: int, unique_imgs: int, flattened: int
    ) -> None:
        self.btn_import_pdf.configure(state="normal", text="Import Cards from PDF...")
        self.progress_bar.set(1.0)
        if not card_paths:
            self.lbl_export_status.configure(text="No cards found in PDF")
            messagebox.showwarning("No Cards Found", "Could not detect any card images inside the selected PDF(s).")
            return

        placed = self.deck.append_cards([CardItem(image_path=p) for p in card_paths], replace=False)
        if self.primary_coord is None and placed:
            self.primary_coord = placed[0]
            self.selected_coords = {placed[0]}
        self.invalidate_all_sheet_previews()
        self._refresh_all()

        self.lbl_export_status.configure(text=f"Imported {len(card_paths)} cards from {total_pages} page(s)")
        extra = f"\nFlattened sheets auto-cropped: {flattened}" if flattened else ""
        messagebox.showinfo(
            "PDF Cards Imported",
            f"Imported {len(card_paths)} card(s) losslessly from {total_pages} PDF page(s)!\n"
            f"Unique raw images extracted: {unique_imgs}{extra}",
        )

    def _on_pdf_import_error(self, err_msg: str) -> None:
        self.btn_import_pdf.configure(state="normal", text="Import Cards from PDF...")
        self.lbl_export_status.configure(text="PDF import failed")
        messagebox.showerror("PDF Import Failed", err_msg)

    def _on_add_sheet(self, is_foil: bool) -> None:
        new_idx = self.deck.add_sheet(is_foil=is_foil)
        self.invalidate_all_sheet_previews()
        self._refresh_all()
        self._scroll_to_sheet(new_idx)

    def _on_clear_deck(self) -> None:
        if self.deck.total_cards() == 0 and self.deck.sheet_count <= 1:
            return
        if not messagebox.askyesno("Clear Deck", "Remove all cards and sheets from the current deck?"):
            return
        self.deck.clear()
        self.selected_coords.clear()
        self.primary_coord = None
        self.invalidate_all_sheet_previews()
        self._refresh_all()

    def _on_pick_default_back(self) -> None:
        path = filedialog.askopenfilename(
            title="Select Default Upright Card Back Image",
            filetypes=[("Image Files", "*.png *.jpg *.jpeg *.webp *.bmp *.tif *.tiff")],
        )
        if not path:
            return
        self.config.default_back_path = path
        self.config.save()
        self.invalidate_all_sheet_previews()
        self._update_default_back_thumb()
        self._update_inspector()
        self.refresh_scroll_viewport()

    def _update_default_back_thumb(self) -> None:
        p = self.config.default_back_path
        if p and Path(p).is_file():
            try:
                img = load_upright_rgb(p)
                img.thumbnail((44, 60), Image.Resampling.BILINEAR)
                self._default_back_ctk_img = ctk.CTkImage(light_image=img, dark_image=img, size=img.size)
                self.lbl_default_back_thumb.configure(image=self._default_back_ctk_img, text="")
                self.lbl_default_back_name.configure(text=Path(p).name)
                return
            except Exception:
                pass
        self._default_back_ctk_img = None
        self.lbl_default_back_thumb.configure(image=None, text="No\nBack")
        self.lbl_default_back_name.configure(text="Not selected")

    # ------------------------------------------------------------------ Selection & Multi-Card Sheet Pairing
    def _on_clear_selection(self) -> None:
        old = set(self.selected_coords)
        self.selected_coords.clear()
        self.primary_coord = None
        for c in old:
            self._style_list_row(c)
        self._update_selection_ui()
        self._update_inspector()
        self._draw_selection_overlays()

    def _select_coord(self, coord: SlotCoord, toggle_multi: bool = False, scroll_into_view: bool = False) -> None:
        """O(1) instant card selection or Ctrl+Click multi-selection (zero sheet re-renders!)."""
        s_idx, slot_idx = coord
        if not (0 <= s_idx < self.deck.sheet_count and 0 <= slot_idx < CARDS_PER_SHEET):
            return

        old_sel = set(self.selected_coords)
        if toggle_multi:
            if coord in self.selected_coords:
                self.selected_coords.remove(coord)
                if self.primary_coord == coord:
                    self.primary_coord = next(iter(self.selected_coords), None)
            else:
                self.selected_coords.add(coord)
                self.primary_coord = coord
        else:
            self.selected_coords = {coord}
            self.primary_coord = coord

        for c in old_sel | self.selected_coords:
            self._style_list_row(c)

        self._update_selection_ui()
        self._update_inspector()
        if scroll_into_view:
            self._scroll_to_sheet(s_idx)
        self._draw_selection_overlays()

    def _on_toggle_multi_select_mode(self) -> None:
        self.multi_select_mode = not self.multi_select_mode
        if self.multi_select_mode:
            self.btn_multi_mode.configure(
                text="☑ Multi-Select",
                fg_color="#0284c7",
                hover_color="#0369a1",
            )
        else:
            self.btn_multi_mode.configure(
                text="☐ Multi-Select",
                fg_color="gray32",
                hover_color="#0284c7",
            )

    def _on_delete_key(self, _event: tk.Event) -> None:
        # Don't intercept Delete when typing in an Entry widget
        focused = self.focus_get()
        if isinstance(focused, (tk.Entry, ctk.CTkEntry)):
            return
        if self.selected_coords:
            self._on_remove_selected()

    def _update_selection_ui(self) -> None:
        # Prune any out-of-bounds coords
        self.selected_coords = {
            (s, sl)
            for (s, sl) in self.selected_coords
            if 0 <= s < self.deck.sheet_count
            and 0 <= sl < CARDS_PER_SHEET
            and self.deck.get_card((s, sl)) is not None
            and not self.deck.get_card((s, sl)).is_empty  # type: ignore[union-attr]
        }
        if self.primary_coord not in self.selected_coords:
            self.primary_coord = next(iter(sorted(self.selected_coords)), None)

        n = len(self.selected_coords)
        self.lbl_sel_info.configure(
            text=f"{n} sel",
            text_color="#38bdf8" if n > 0 else "gray70",
        )
        state = "normal" if n > 0 else "disabled"
        self.btn_to_new_sheet.configure(state=state)
        self.btn_to_foil_sheet.configure(state=state)
        self.btn_pair_sheet.configure(state=state)
        self.btn_delete_selected.configure(
            state=state,
            text=f"Delete ({n})" if n > 1 else "Delete Selected",
        )
        self.btn_clear_sel.configure(state=state)

    def _on_move_selected_to_new_sheet(self, is_foil: bool) -> None:
        if not self.selected_coords:
            return
        moved = self.deck.move_cards_to_new_sheet(
            list(self.selected_coords), is_foil=is_foil, remove_now_empty_sources=True
        )
        self.selected_coords = set(moved)
        self.primary_coord = moved[0] if moved else None
        self.invalidate_all_sheet_previews()
        self._refresh_all()
        if moved:
            self._scroll_to_sheet(moved[0][0])

    def _on_pair_selected_to_sheet(self) -> None:
        if not self.selected_coords:
            return
        num_sheets = self.deck.sheet_count
        foil_nums = [i + 1 for i in self.deck.foil_sheet_indices()]
        foil_hint = f"\nFOIL sheets: {', '.join(str(n) for n in foil_nums)}" if foil_nums else ""
        # Show open slot counts per sheet so user knows where space is
        summary_lines = []
        for i, s in enumerate(self.deck.sheets):
            open_slots = CARDS_PER_SHEET - s.card_count
            star = " ★FOIL" if s.is_foil else ""
            if open_slots > 0 or s.is_foil:
                summary_lines.append(f"  Sheet {i + 1}{star}: {s.card_count}/{CARDS_PER_SHEET} ({open_slots} open)")
        avail_hint = ("\n\nSheets with open slots / FOIL:\n" + "\n".join(summary_lines[:10])) if summary_lines else ""

        default_sheet = (self.primary_coord[0] + 1) if self.primary_coord else 1
        target = simpledialog.askinteger(
            "Pair Selected Cards into Sheet",
            f"Move {len(self.selected_coords)} selected card(s) into Sheet # (1 to {num_sheets}):{foil_hint}{avail_hint}",
            minvalue=1,
            maxvalue=num_sheets,
            initialvalue=default_sheet,
            parent=self,
        )
        if target is None:
            return

        moved = self.deck.move_cards_to_existing_sheet(
            list(self.selected_coords),
            target_sheet_idx=target - 1,
            remove_now_empty_sources=True,
        )
        if moved:
            self.selected_coords = set(moved)
            self.primary_coord = moved[0]
            self.invalidate_all_sheet_previews()
            self._refresh_all()
            self._scroll_to_sheet(moved[0][0])

    def _on_toggle_sheet_foil(self, sheet_idx: int) -> None:
        if not (0 <= sheet_idx < self.deck.sheet_count):
            return
        self.deck.toggle_sheet_foil(sheet_idx)
        uid = self.deck.sheets[sheet_idx].uid
        self._sheet_photo_cache.pop(uid, None)
        self._rendered_canvas_sheets.discard(sheet_idx)
        self._update_foil_status_ui()
        for sl in range(CARDS_PER_SHEET):
            self._refresh_single_list_row((sheet_idx, sl))
        self.refresh_scroll_viewport()

    def _on_delete_sheet(self, sheet_idx: int) -> None:
        if not (0 <= sheet_idx < self.deck.sheet_count):
            return
        sheet = self.deck.sheets[sheet_idx]
        if not sheet.is_completely_empty:
            if not messagebox.askyesno(
                "Delete Sheet",
                f"Sheet {sheet_idx + 1} still has {sheet.card_count} card(s). Delete the entire sheet?",
            ):
                return
        self.deck.remove_sheet(sheet_idx)
        self.selected_coords.clear()
        self.primary_coord = None
        self.invalidate_all_sheet_previews()
        self._refresh_all()

    def _on_use_default_back(self) -> None:
        if not self.selected_coords:
            return
        touched_sheets: set[int] = set()
        for coord in self.selected_coords:
            card = self.deck.get_card(coord)
            if card is not None:
                card.custom_back_path = None
                touched_sheets.add(coord[0])
                self._refresh_single_list_row(coord)
        self._invalidate_sheets(touched_sheets)
        self._update_trim_counter()
        self._update_deck_summary()
        self._update_inspector()
        self.refresh_scroll_viewport()

    def _on_assign_custom_back(self) -> None:
        if not self.selected_coords:
            messagebox.showinfo("No Card Selected", "Select at least one card first.")
            return
        primary = self.deck.get_card(self.primary_coord) if self.primary_coord else None
        label = primary.display_name if primary else f"{len(self.selected_coords)} cards"
        path = filedialog.askopenfilename(
            title=f"Select Upright Custom Back for {label}",
            filetypes=[("Image Files", "*.png *.jpg *.jpeg *.webp *.bmp *.tif *.tiff")],
        )
        if not path:
            return
        touched_sheets: set[int] = set()
        for coord in self.selected_coords:
            card = self.deck.get_card(coord)
            if card is not None and not card.is_empty:
                card.custom_back_path = path
                touched_sheets.add(coord[0])
                self._refresh_single_list_row(coord)
        self._invalidate_sheets(touched_sheets)
        self._update_trim_counter()
        self._update_deck_summary()
        self._update_inspector()
        self.refresh_scroll_viewport()

    def _set_selected_bleed(self, mode: BleedMode) -> None:
        if not self.selected_coords:
            return
        touched_sheets: set[int] = set()
        for coord in self.selected_coords:
            card = self.deck.get_card(coord)
            if card is not None:
                card.bleed_mode = mode
                touched_sheets.add(coord[0])
                self._refresh_single_list_row(coord)
        self._invalidate_sheets(touched_sheets)
        self._update_trim_counter()
        self._update_inspector()
        self.refresh_scroll_viewport()

    def _on_card_bleed_changed(self, value: str) -> None:
        mapping: dict[str, BleedMode] = {"Auto": "auto", "Force Trim": "force_trim", "No Trim": "no_trim"}
        self._set_selected_bleed(mapping.get(value, "auto"))

    def _on_duplicate_selected(self) -> None:
        if self.primary_coord is None:
            return
        new_coord = self.deck.duplicate_slot(self.primary_coord)
        if new_coord is None:
            return
        self.primary_coord = new_coord
        self.selected_coords = {new_coord}
        self.invalidate_all_sheet_previews()
        self._refresh_all()
        self._scroll_to_sheet(new_coord[0])

    def _on_move_selected(self, delta: int) -> None:
        """O(1) instant adjacent slot swap — invalidates only the 1-2 touched sheets."""
        if self.primary_coord is None:
            return
        old_coord = self.primary_coord
        new_coord = self.deck.move_slot_step(old_coord, delta)
        if new_coord is None:
            return
        self.primary_coord = new_coord
        self.selected_coords = {new_coord}
        self._invalidate_sheets({old_coord[0], new_coord[0]})
        self._rebuild_card_list()
        self._update_selection_ui()
        self._update_inspector()
        self.refresh_scroll_viewport()
        if new_coord[0] != old_coord[0]:
            self._scroll_to_sheet(new_coord[0])

    def _on_remove_selected(self) -> None:
        if not self.selected_coords:
            return
        if len(self.selected_coords) > 1:
            if not messagebox.askyesno(
                "Delete Selected Cards",
                f"Remove {len(self.selected_coords)} selected cards from the deck?",
            ):
                return
        prev_sheet_count = self.deck.sheet_count
        touched_sheets = {s for s, _sl in self.selected_coords}
        self.deck.remove_coords(self.selected_coords, compact_empty_sheets=True)
        self.selected_coords.clear()
        self.primary_coord = None

        if self.deck.sheet_count == prev_sheet_count:
            # Fast in-place redraw of ONLY the affected sheet(s) — zero flicker, no disappearing pages!
            self._invalidate_sheets(touched_sheets)
        else:
            self.invalidate_all_sheet_previews()
        self._refresh_all()

    # ------------------------------------------------------------------ Virtualized Smooth-Scroll Canvas
    def _block_height(self) -> int:
        return SHEET_HEADER_H + self._sheet_h + SHEET_GAP

    def _sheet_top_y(self, sheet_idx: int) -> int:
        return SHEET_TOP_PAD + sheet_idx * self._block_height()

    def invalidate_all_sheet_previews(self) -> None:
        self._sheet_photo_cache.clear()
        self._rendered_canvas_sheets.clear()
        self._visible_hitboxes.clear()
        self._header_buttons.clear()
        self.preview_canvas.delete("all")

    def _invalidate_sheets(self, sheet_indices: set[int]) -> None:
        for s_idx in sheet_indices:
            if 0 <= s_idx < self.deck.sheet_count:
                uid = self.deck.sheets[s_idx].uid
                self._sheet_photo_cache.pop(uid, None)
            self._rendered_canvas_sheets.discard(s_idx)
            self.preview_canvas.delete(f"sheet_{s_idx}")

    def _on_toggle_side(self, val: str) -> None:
        self.preview_side = "back" if val == "Back View" else "front"
        self.invalidate_all_sheet_previews()
        self.refresh_scroll_viewport()

    def _on_canvas_resize(self, _event: tk.Event) -> None:
        if self._resize_after_id is not None:
            self.after_cancel(self._resize_after_id)
        self._resize_after_id = self.after(70, self._handle_canvas_resize)

    def _handle_canvas_resize(self) -> None:
        self._resize_after_id = None
        cw = max(320, self.preview_canvas.winfo_width())
        ch = max(420, self.preview_canvas.winfo_height())
        new_h = min(max(440, ch - 86), int((cw - 40) * (11.0 / 8.5)))
        new_w = int(round(new_h * (8.5 / 11.0)))
        new_ox = max(12, (cw - new_w) // 2)
        if abs(new_h - self._sheet_h) > 6 or abs(new_ox - self._sheet_origin_x) > 4:
            self._sheet_h = new_h
            self._sheet_w = new_w
            self._sheet_origin_x = new_ox
            self.invalidate_all_sheet_previews()
        self.refresh_scroll_viewport()

    def _on_scrollbar_move(self, *args: object) -> None:
        self.preview_canvas.yview(*args)
        self._schedule_visible_render()

    def _on_canvas_yscroll_set(self, first: str, last: str) -> None:
        self.preview_scrollbar.set(float(first), float(last))
        self._schedule_visible_render()

    def _smooth_scroll_units(self, units: int) -> None:
        self.preview_canvas.yview_scroll(units, "units")
        self._schedule_visible_render()

    def _on_canvas_mousewheel(self, event: tk.Event) -> None:
        delta = getattr(event, "delta", 0)
        if delta == 0:
            return
        # Smooth continuous scrolling (3 * 20px = 60px per standard wheel notch)
        steps = int(round((-delta / 120.0) * 3))
        if steps == 0:
            steps = -1 if delta > 0 else 1
        self._smooth_scroll_units(steps)

    def _schedule_visible_render(self) -> None:
        if self._scroll_render_after_id is not None:
            return
        self._scroll_render_after_id = self.after(10, self._run_scheduled_visible_render)

    def _run_scheduled_visible_render(self) -> None:
        self._scroll_render_after_id = None
        self._ensure_visible_sheets_rendered()

    def _scroll_to_sheet(self, sheet_idx: int) -> None:
        if self.deck.sheet_count <= 0:
            return
        sheet_idx = max(0, min(sheet_idx, self.deck.sheet_count - 1))
        total_h = max(1, SHEET_TOP_PAD + self.deck.sheet_count * self._block_height() + 24)
        target_y = max(0, self._sheet_top_y(sheet_idx) - 8)
        self.preview_canvas.yview_moveto(min(1.0, target_y / float(total_h)))
        self.preview_canvas.update_idletasks()
        self._ensure_visible_sheets_rendered()

    def refresh_scroll_viewport(self) -> None:
        num_sheets = self.deck.sheet_count
        cw = max(320, self.preview_canvas.winfo_width())
        ch = max(400, self.preview_canvas.winfo_height())
        self._sheet_origin_x = max(12, (cw - self._sheet_w) // 2)
        total_h = SHEET_TOP_PAD + num_sheets * self._block_height() + 24
        self.preview_canvas.configure(scrollregion=(0, 0, cw, total_h))

        # Clamp scroll position if content shrank (e.g., after deleting a sheet)
        if total_h <= ch:
            self.preview_canvas.yview_moveto(0.0)
        else:
            first, last = self.preview_canvas.yview()
            if first >= 1.0 or last > 1.0:
                self.preview_canvas.yview_moveto(max(0.0, 1.0 - (ch / float(total_h))))

        self.preview_canvas.update_idletasks()
        self.lbl_sheet_info.configure(text=f"{num_sheets} Sheet{'s' if num_sheets != 1 else ''}")
        self._ensure_visible_sheets_rendered()
        # Safety pass after Tk settles scrollregion geometry so pages never vanish
        self._schedule_visible_render()

    def _get_or_render_sheet(self, sheet_idx: int) -> tuple[ImageTk.PhotoImage, list[PreviewHitbox]]:
        sheet = self.deck.sheets[sheet_idx]
        sheet_sig = tuple(
            (c.image_path, c.custom_back_path, c.bleed_mode) if c else None for c in sheet.slots
        )
        cache_key = (
            self.preview_side,
            self._sheet_h,
            sheet.is_foil,
            sheet_sig,
            self.template.pdf_path if self.template else None,
            self.config.default_back_path,
            self.config.flip_mode,
            self.config.back_x_offset_mm,
            self.config.back_y_offset_mm,
            self.config.back_bleed_enabled,
            self.config.back_bleed_expand_mm,
            self.config.back_bleed_mode,
            self.config.auto_trim_bleed,
            self.config.manual_trim_mm,
            self.config.card_width_mm,
            self.config.card_height_mm,
            self.config.card_gap_mm,
        )

        cached = self._sheet_photo_cache.get(sheet.uid)
        if cached is not None and cached[0] == cache_key:
            self._sheet_photo_cache.move_to_end(sheet.uid)
            return cached[1], cached[2]

        rendered = render_sheet_preview(
            template=self.template,
            sheet_cards=sheet.slots,
            config=self.config,
            side=self.preview_side,
            selected_slot_index=None,
            preview_height=self._sheet_h,
            thumb_cache=self.thumb_cache,
            is_foil=sheet.is_foil,
        )
        photo = ImageTk.PhotoImage(rendered.image)
        self._sheet_photo_cache[sheet.uid] = (cache_key, photo, rendered.hitboxes)
        if len(self._sheet_photo_cache) > MAX_CACHED_SHEET_PHOTOS:
            self._sheet_photo_cache.popitem(last=False)
        return photo, rendered.hitboxes

    def _ensure_visible_sheets_rendered(self) -> None:
        num_sheets = self.deck.sheet_count
        if num_sheets == 0:
            return

        ch = max(400, self.preview_canvas.winfo_height())
        view_top = self.preview_canvas.canvasy(0)
        view_bot = self.preview_canvas.canvasy(ch)
        bh = self._block_height()

        first_vis = max(0, int((view_top - SHEET_TOP_PAD) // bh) - 1)
        last_vis = min(num_sheets - 1, int((view_bot - SHEET_TOP_PAD) // bh) + 1)
        wanted = set(range(first_vis, last_vis + 1))

        # Unload canvas items for sheets scrolled far off-screen
        for stale in list(self._rendered_canvas_sheets - wanted):
            self.preview_canvas.delete(f"sheet_{stale}")
            self._rendered_canvas_sheets.discard(stale)
            self._visible_hitboxes.pop(stale, None)
            self._header_buttons.pop(stale, None)

        # Render newly visible sheets
        for s_idx in sorted(wanted):
            if s_idx in self._rendered_canvas_sheets:
                continue
            self._draw_sheet_block(s_idx)

        self._draw_selection_overlays()

    def _draw_sheet_block(self, sheet_idx: int) -> None:
        sheet = self.deck.sheets[sheet_idx]
        tag = f"sheet_{sheet_idx}"
        self.preview_canvas.delete(tag)

        ox = self._sheet_origin_x
        top_y = self._sheet_top_y(sheet_idx)
        img_y = top_y + SHEET_HEADER_H
        photo, hitboxes = self._get_or_render_sheet(sheet_idx)
        sw = photo.width()

        # Header bar above sheet
        hdr_bg = "#3b2f0b" if sheet.is_foil else "#222228"
        self.preview_canvas.create_rectangle(
            ox, top_y, ox + sw, img_y - 2, fill=hdr_bg, outline="#3f3f46", width=1, tags=tag
        )
        foil_txt = "  ★ FOIL" if sheet.is_foil else ""
        self.preview_canvas.create_text(
            ox + 10,
            top_y + (SHEET_HEADER_H - 2) // 2,
            text=f"Sheet {sheet_idx + 1} of {self.deck.sheet_count}  ({sheet.card_count}/{CARDS_PER_SHEET} cards){foil_txt}",
            fill="#fde68a" if sheet.is_foil else "#e4e4e7",
            font=("Segoe UI", 10, "bold"),
            anchor="w",
            tags=tag,
        )

        # Clickable FOIL toggle button on header
        del_rect: Optional[tuple[int, int, int, int]] = None
        right_x = ox + sw - 8
        if self.deck.sheet_count > 1:
            dx0, dy0, dx1, dy1 = right_x - 24, top_y + 5, right_x, img_y - 7
            self.preview_canvas.create_rectangle(
                dx0, dy0, dx1, dy1, fill="#7f1d1d", outline="", tags=tag
            )
            self.preview_canvas.create_text(
                (dx0 + dx1) // 2, (dy0 + dy1) // 2, text="✕", fill="#ffffff", font=("Segoe UI", 9, "bold"), tags=tag
            )
            del_rect = (dx0, dy0, dx1, dy1)
            right_x = dx0 - 6

        fx0, fy0, fx1, fy1 = right_x - 108, top_y + 5, right_x, img_y - 7
        foil_btn_bg = "#ca8a04" if sheet.is_foil else "#3f3f46"
        foil_btn_lbl = "★ FOIL (On)" if sheet.is_foil else "☆ Mark FOIL"
        self.preview_canvas.create_rectangle(
            fx0, fy0, fx1, fy1, fill=foil_btn_bg, outline="", tags=tag
        )
        self.preview_canvas.create_text(
            (fx0 + fx1) // 2,
            (fy0 + fy1) // 2,
            text=foil_btn_lbl,
            fill="#ffffff",
            font=("Segoe UI", 9, "bold"),
            tags=tag,
        )
        self._header_buttons[sheet_idx] = ((fx0, fy0, fx1, fy1), del_rect)

        # Sheet preview image
        self.preview_canvas.create_image(ox, img_y, anchor="nw", image=photo, tags=tag)
        self._visible_hitboxes[sheet_idx] = hitboxes
        self._rendered_canvas_sheets.add(sheet_idx)

    def _draw_selection_overlays(self) -> None:
        """Draw crisp cyan (primary) & amber (multi-selected) rectangles directly on Tk canvas (0 ms)."""
        self.preview_canvas.delete("sel_box")
        ox = self._sheet_origin_x
        for s_idx in self._rendered_canvas_sheets:
            hitboxes = self._visible_hitboxes.get(s_idx)
            if not hitboxes:
                continue
            img_y = self._sheet_top_y(s_idx) + SHEET_HEADER_H
            for hb in hitboxes:
                coord = (s_idx, hb.slot_index)
                if coord not in self.selected_coords:
                    continue
                is_primary = coord == self.primary_coord
                color = "#00c8ff" if is_primary else "#f59e0b"
                self.preview_canvas.create_rectangle(
                    ox + hb.x0 - 2,
                    img_y + hb.y0 - 2,
                    ox + hb.x1 + 2,
                    img_y + hb.y1 + 2,
                    outline=color,
                    width=3,
                    tags="sel_box",
                )

    def _hit_test_canvas(self, event_x: int, event_y: int) -> tuple[Optional[str], Optional[object]]:
        cx = int(self.preview_canvas.canvasx(event_x))
        cy = int(self.preview_canvas.canvasy(event_y))

        # Check sheet header buttons first
        for s_idx, (foil_rect, del_rect) in self._header_buttons.items():
            fx0, fy0, fx1, fy1 = foil_rect
            if fx0 <= cx <= fx1 and fy0 <= cy <= fy1:
                return ("foil_btn", s_idx)
            if del_rect is not None:
                dx0, dy0, dx1, dy1 = del_rect
                if dx0 <= cx <= dx1 and dy0 <= cy <= dy1:
                    return ("del_sheet_btn", s_idx)

        # Check visible sheet card slots
        ox = self._sheet_origin_x
        for s_idx in self._rendered_canvas_sheets:
            img_y = self._sheet_top_y(s_idx) + SHEET_HEADER_H
            if not (img_y <= cy <= img_y + self._sheet_h):
                continue
            px = cx - ox
            py = cy - img_y
            for hb in self._visible_hitboxes.get(s_idx, []):
                if hb.x0 <= px <= hb.x1 and hb.y0 <= py <= hb.y1:
                    return ("slot", (s_idx, hb.slot_index))
        return (None, None)

    def _on_canvas_left_click(self, event: tk.Event) -> None:
        kind, payload = self._hit_test_canvas(event.x, event.y)
        if kind == "foil_btn" and isinstance(payload, int):
            self._on_toggle_sheet_foil(payload)
            return
        if kind == "del_sheet_btn" and isinstance(payload, int):
            self._on_delete_sheet(payload)
            return
        if kind == "slot" and isinstance(payload, tuple):
            coord: SlotCoord = payload
            card = self.deck.get_card(coord)
            if card is not None and not card.is_empty:
                ctrl_held = bool(getattr(event, "state", 0) & 0x0004)
                self._select_coord(coord, toggle_multi=(ctrl_held or self.multi_select_mode), scroll_into_view=False)

    def _on_canvas_right_click(self, event: tk.Event) -> None:
        kind, payload = self._hit_test_canvas(event.x, event.y)
        if kind == "slot" and isinstance(payload, tuple):
            coord: SlotCoord = payload
            card = self.deck.get_card(coord)
            if card is not None and not card.is_empty:
                if coord not in self.selected_coords:
                    self._select_coord(coord, toggle_multi=False, scroll_into_view=False)
                try:
                    self.slot_menu.tk_popup(event.x_root, event.y_root)
                finally:
                    self.slot_menu.grab_release()

    # ------------------------------------------------------------------ Fast Upright List & Inspector
    def _refresh_all(self) -> None:
        self._update_trim_counter()
        self._update_foil_status_ui()
        self._update_selection_ui()
        self._rebuild_card_list()
        self._update_inspector()
        self.refresh_scroll_viewport()

    def _update_deck_summary(self) -> None:
        self.lbl_deck_summary.configure(
            text=f"Deck: {self.deck.total_cards()} cards ({self.deck.total_dfc()} DFC)"
        )

    def _update_foil_status_ui(self) -> None:
        foils = self.deck.foil_sheet_indices()
        if foils:
            nums = ", ".join(f"P{i + 1}" for i in foils)
            self.lbl_foil_count.configure(
                text=f"★ Foil Sheets: {len(foils)} ({nums})",
                fg_color="#ca8a04",
            )
        else:
            self.lbl_foil_count.configure(
                text="Foil Sheets: 0",
                fg_color=("gray45", "gray30"),
            )

    def _update_trim_counter(self) -> None:
        count = 0
        for sheet in self.deck.sheets:
            for card in sheet.slots:
                if card is None or card.is_empty:
                    continue
                if will_card_be_trimmed(
                    card.image_path, card.bleed_mode, self.config.auto_trim_bleed, self.config.manual_trim_mm
                ):
                    count += 1
                if card.is_dfc and will_card_be_trimmed(
                    card.custom_back_path, card.bleed_mode, self.config.auto_trim_bleed, self.config.manual_trim_mm
                ):
                    count += 1
        self.lbl_trim_count.configure(text=f"Auto-Trimmed: {count}")

    def _get_mini_thumb(self, image_path: Optional[str]) -> Optional[ImageTk.PhotoImage]:
        if not image_path:
            return None
        cached = self._mini_thumb_cache.get(image_path)
        if cached is not None:
            return cached
        base = self.thumb_cache.get_upright(image_path, max_side=64)
        if base is None:
            return None
        thumb = base.copy()
        thumb.thumbnail((28, 40), Image.Resampling.BILINEAR)
        photo = ImageTk.PhotoImage(thumb)
        if len(self._mini_thumb_cache) > 500:
            self._mini_thumb_cache.clear()
        self._mini_thumb_cache[image_path] = photo
        return photo

    def _row_colors(self, coord: SlotCoord) -> tuple[str, str]:
        if coord == self.primary_coord:
            return ("#1e3a8a", "#ffffff")
        if coord in self.selected_coords:
            return ("#92400e", "#ffffff")
        if 0 <= coord[0] < self.deck.sheet_count and self.deck.sheets[coord[0]].is_foil:
            return ("#3a2e0c", "#fde68a")
        return ("#26262b", "#e4e4e7")

    def _format_row_text(self, coord: SlotCoord) -> str:
        s_idx, slot_idx = coord
        card = self.deck.get_card(coord)
        if card is None:
            return f"P{s_idx + 1}-S{slot_idx + 1}  (Empty)"
        foil_prefix = "★" if self.deck.sheets[s_idx].is_foil else ""
        badges = []
        if card.is_dfc:
            badges.append("[DFC]")
        if not card.is_empty and will_card_be_trimmed(
            card.image_path, card.bleed_mode, self.config.auto_trim_bleed, self.config.manual_trim_mm
        ):
            badges.append("[TRIM]")
        badge_str = (" " + " ".join(badges)) if badges else ""
        return f"{foil_prefix}P{s_idx + 1}-S{slot_idx + 1}  {card.display_name[:20]}{badge_str}"

    def _style_list_row(self, coord: SlotCoord) -> None:
        widgets = self._list_rows.get(coord)
        if widgets is None:
            return
        row, lbl_t, lbl_n, _btn_dup, _btn_del = widgets
        bg, fg = self._row_colors(coord)
        is_sel = coord in self.selected_coords
        row.configure(bg=bg)
        lbl_t.configure(bg=bg)
        lbl_n.configure(bg=bg, fg=fg, font=("Segoe UI", 9, "bold" if is_sel else "normal"))

    def _refresh_single_list_row(self, coord: SlotCoord) -> None:
        widgets = self._list_rows.get(coord)
        if widgets is None:
            return
        card = self.deck.get_card(coord)
        row, lbl_t, lbl_n, _btn_dup, _btn_del = widgets
        bg, fg = self._row_colors(coord)
        is_sel = coord in self.selected_coords
        row.configure(bg=bg)
        photo = self._get_mini_thumb(card.image_path) if (card and not card.is_empty) else None
        if photo is not None:
            lbl_t.configure(image=photo, text="", bg=bg)
        else:
            lbl_t.configure(image="", text="—", bg=bg, fg="#9ca3af")
        lbl_n.configure(
            text=self._format_row_text(coord),
            bg=bg,
            fg=fg,
            font=("Segoe UI", 9, "bold" if is_sel else "normal"),
        )

    def _rebuild_card_list(self) -> None:
        for child in self.card_list_frame.winfo_children():
            child.destroy()
        self._list_rows.clear()
        self._update_deck_summary()

        coords = self.deck.all_non_empty_coords()
        if not coords:
            ctk.CTkLabel(
                self.card_list_frame,
                text="Load a folder of card images,\nimport a PDF, or click '+ Add Images'.",
                text_color="gray60",
                justify="center",
            ).grid(row=0, column=0, pady=30)
            return

        for row_num, coord in enumerate(coords):
            card = self.deck.get_card(coord)
            if card is None:
                continue
            bg, fg = self._row_colors(coord)
            is_sel = coord in self.selected_coords

            row = tk.Frame(self.card_list_frame, bg=bg, bd=0, highlightthickness=0, cursor="hand2")
            row.grid(row=row_num, column=0, sticky="ew", pady=1)
            row.grid_columnconfigure(1, weight=1)

            photo = self._get_mini_thumb(card.image_path)
            if photo is not None:
                lbl_t = tk.Label(row, image=photo, bg=bg, bd=0, width=30, height=40)
            else:
                lbl_t = tk.Label(row, text="?", bg=bg, fg="#9ca3af", bd=0, width=4, height=2)
            lbl_t.grid(row=0, column=0, padx=(4, 5), pady=2)

            lbl_n = tk.Label(
                row,
                text=self._format_row_text(coord),
                bg=bg,
                fg=fg,
                anchor="w",
                font=("Segoe UI", 9, "bold" if is_sel else "normal"),
                bd=0,
            )
            lbl_n.grid(row=0, column=1, sticky="ew", padx=(0, 4))

            btn_dup = tk.Button(
                row,
                text="+1",
                width=3,
                bg="#3f3f46",
                fg="#ffffff",
                activebackground="#52525b",
                activeforeground="#ffffff",
                relief="flat",
                bd=0,
                font=("Segoe UI", 8),
                cursor="hand2",
                command=lambda c=coord: (self._select_coord(c, False, False), self._on_duplicate_selected()),
            )
            btn_dup.grid(row=0, column=2, padx=2, pady=4)

            btn_del = tk.Button(
                row,
                text="✕",
                width=2,
                bg="#7f1d1d",
                fg="#ffffff",
                activebackground="#991b1b",
                activeforeground="#ffffff",
                relief="flat",
                bd=0,
                font=("Segoe UI", 8),
                cursor="hand2",
                command=lambda c=coord: (self._select_coord(c, False, False), self._on_remove_selected()),
            )
            btn_del.grid(row=0, column=3, padx=(0, 4), pady=4)

            def _on_row_click(ev: tk.Event, c: SlotCoord = coord) -> None:
                ctrl = bool(getattr(ev, "state", 0) & 0x0004)
                multi = ctrl or self.multi_select_mode
                self._select_coord(c, toggle_multi=multi, scroll_into_view=not multi)

            for w in (row, lbl_t, lbl_n):
                w.bind("<Button-1>", _on_row_click)

            self._list_rows[coord] = (row, lbl_t, lbl_n, btn_dup, btn_del)

    def _update_inspector(self) -> None:
        card = self.deck.get_card(self.primary_coord) if self.primary_coord else None
        if card is None or self.primary_coord is None:
            self.lbl_insp_title.configure(text="Click any card in the preview or list")
            self.lbl_insp_front.configure(image="", text="—")
            self.lbl_insp_back.configure(image="", text="—")
            self.lbl_insp_back_hdr.configure(text="Back (Default)")
            self.lbl_insp_meta.configure(text="")
            self._insp_front_photo = None
            self._insp_back_photo = None
            return

        s_idx, slot_idx = self.primary_coord
        extra = f" (+{len(self.selected_coords) - 1} more)" if len(self.selected_coords) > 1 else ""
        self.lbl_insp_title.configure(
            text=f"Sheet {s_idx + 1} • Slot {slot_idx + 1}: {card.display_name}{extra}"
        )

        # Front upright preview (native tk.Label + ImageTk.PhotoImage)
        if not card.is_empty and card.image_path and Path(card.image_path).is_file():
            f_img = self.thumb_cache.get_upright(card.image_path, max_side=240)
            if f_img is not None:
                ft = f_img.copy()
                ft.thumbnail((111, 156), Image.Resampling.BILINEAR)
                f_photo = ImageTk.PhotoImage(ft)
                self.lbl_insp_front.configure(image=f_photo, text="")
                self._insp_front_photo = f_photo
            else:
                self.lbl_insp_front.configure(image="", text="Error")
                self._insp_front_photo = None
            try:
                w, h = get_upright_dimensions(card.image_path)
                ratio = w / float(h) if h else 0.0
                trimmed = will_card_be_trimmed(
                    card.image_path, card.bleed_mode, self.config.auto_trim_bleed, self.config.manual_trim_mm
                )
                self.lbl_insp_meta.configure(
                    text=f"Source: {w}x{h} px (ratio {ratio:.3f}) • Bleed Trim: {'YES' if trimmed else 'No'}"
                )
            except Exception:
                self.lbl_insp_meta.configure(text="")
        else:
            self.lbl_insp_front.configure(image="", text="Empty")
            self._insp_front_photo = None
            self.lbl_insp_meta.configure(text="")

        # Back upright preview (native tk.Label + ImageTk.PhotoImage)
        if card.is_dfc and card.custom_back_path and Path(card.custom_back_path).is_file():
            self.lbl_insp_back_hdr.configure(text="Back (Custom DFC)")
            back_path = card.custom_back_path
        else:
            self.lbl_insp_back_hdr.configure(text="Back (Default)")
            back_path = self.config.default_back_path

        if not card.is_empty and back_path and Path(back_path).is_file():
            b_img = self.thumb_cache.get_upright(back_path, max_side=240)
            if b_img is not None:
                bt = b_img.copy()
                bt.thumbnail((111, 156), Image.Resampling.BILINEAR)
                b_photo = ImageTk.PhotoImage(bt)
                self.lbl_insp_back.configure(image=b_photo, text="")
                self._insp_back_photo = b_photo
            else:
                self.lbl_insp_back.configure(image="", text="Error")
                self._insp_back_photo = None
        else:
            self.lbl_insp_back.configure(image="", text="No Back")
            self._insp_back_photo = None

        rev_map = {"auto": "Auto", "force_trim": "Force Trim", "no_trim": "No Trim"}
        self.seg_card_bleed.set(rev_map.get(card.bleed_mode, "Auto"))

    # ------------------------------------------------------------------ Feature 6: Export
    def _on_pick_output_dir(self) -> None:
        folder = filedialog.askdirectory(
            title="Select Export Output Folder",
            initialdir=self.var_output_dir.get() or None,
        )
        if not folder:
            return
        self.var_output_dir.set(folder)
        self.config.output_dir = folder
        self.config.save()

    def _on_open_output_folder(self) -> None:
        out_dir = self.var_output_dir.get().strip() or str(get_app_base_dir() / "output")
        try:
            open_folder_in_explorer(out_dir)
        except Exception as exc:
            messagebox.showerror("Open Folder Failed", str(exc))

    def _on_generate_pdfs(self) -> None:
        if self._is_exporting:
            return
        self._on_settings_changed()

        if self.template is None:
            messagebox.showwarning(
                "Template PDF Required",
                "Please load your Cricut Template PDF (cricut_template.pdf) first so the app "
                "can align cards to Cricut's exact 6 boxes and 4 corner sensor marks.",
            )
            return

        if self.deck.total_cards() == 0:
            messagebox.showwarning("No Cards Loaded", "Add at least one card image before exporting.")
            return

        out_dir = self.var_output_dir.get().strip() or str(get_app_base_dir() / "output")
        self.config.output_dir = out_dir
        self.config.save()

        self._is_exporting = True
        self.btn_generate.configure(state="disabled", text="Generating 600 DPI PDFs...")
        self.progress_bar.set(0)
        self.lbl_export_status.configure(text="Starting 600 DPI export...")

        sheets_snapshot = [
            DeckSheet(slots=list(s.slots), is_foil=s.is_foil, uid=s.uid) for s in self.deck.sheets
        ]
        template_ref = self.template

        def _progress(step: int, total: int, msg: str) -> None:
            frac = step / float(max(1, total))
            self.after(0, lambda f=frac, m=msg: self._update_export_progress(f, m))

        def _worker() -> None:
            try:
                res = export_sheets_pdfs(
                    template=template_ref,
                    sheets=sheets_snapshot,
                    config=self.config,
                    output_dir=out_dir,
                    progress_cb=_progress,
                )
                self.after(0, lambda: self._on_export_complete(res))
            except Exception as exc:
                self.after(0, lambda err=str(exc): self._on_export_error(err))

        threading.Thread(target=_worker, daemon=True).start()

    def _update_export_progress(self, frac: float, msg: str) -> None:
        self.progress_bar.set(frac)
        self.lbl_export_status.configure(text=msg)

    def _on_export_complete(self, res: ExportResult) -> None:
        self._is_exporting = False
        self.btn_generate.configure(state="normal", text="Generate 600 DPI PDFs")
        self.progress_bar.set(1.0)
        self.lbl_export_status.configure(
            text=f"Done! {res.page_count} sheet(s), {res.total_cards_placed} cards exported."
        )
        png_note = f"\nPNG files saved: {len(res.png_paths)}" if res.png_paths else ""
        foil_note = ""
        if res.foil_sheet_numbers:
            nums = ", ".join(str(n) for n in res.foil_sheet_numbers)
            foil_note = f"\n★ FOIL Star printed on Sheet(s): {nums}"

        rev_note = f" (Reversed: Page {res.page_count} → 1)" if (res.backs_reversed and res.page_count > 1) else ""
        messagebox.showinfo(
            "600 DPI Export Complete",
            f"Exported {res.page_count} sheet(s) ({res.total_cards_placed} cards) at 600 DPI:\n\n"
            f"Fronts PDF: {res.fronts_pdf.name}\n"
            f"Backs PDF:  {res.backs_pdf.name}{rev_note}{foil_note}{png_note}\n\n"
            f"Auto-trimmed fronts: {res.trimmed_front_count} | custom backs: {res.trimmed_back_count}\n"
            f"Output folder:\n{res.fronts_pdf.parent}",
        )

    def _on_export_error(self, err_msg: str) -> None:
        self._is_exporting = False
        self.btn_generate.configure(state="normal", text="Generate 600 DPI PDFs")
        self.lbl_export_status.configure(text="Export failed")
        messagebox.showerror("Export Failed", err_msg)

    def _on_close(self) -> None:
        try:
            self.config.window_geometry = self.geometry()
            self.config.save()
        except Exception:
            pass
        self.destroy()


def run_app() -> None:
    app = ProxyStudioApp()
    app.mainloop()
