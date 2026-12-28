"""CustomTkinter Windows 11 Desktop GUI for Cricut Joy Xtra 600 DPI Proxy Studio."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import tkinter as tk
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
from .models import BleedMode, CardItem
from .pdf_exporter import CARDS_PER_SHEET, ExportResult, chunk_deck_into_sheets, export_deck_pdfs
from .pdf_importer import PdfImportResult, extract_cards_from_pdf
from .preview_renderer import PreviewHitbox, PreviewSide, ThumbnailCache, render_sheet_preview
from .svg_generator import generate_master_svg
from .template_detector import LoadedTemplate, TemplateDetectionError, load_cricut_template

SUPPORTED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}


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
            text="Default: 62.70 x 87.60 mm with 0.50 mm gap (MTG / Standard TCG).",
            font=ctk.CTkFont(size=11),
            text_color=("gray40", "gray65"),
        ).pack(anchor="w", pady=(8, 12))

        btns = ctk.CTkFrame(frame, fg_color="transparent")
        btns.pack(fill="x", side="bottom")
        ctk.CTkButton(btns, text="Reset Defaults", fg_color="gray40", command=self._reset).pack(
            side="left"
        )
        ctk.CTkButton(btns, text="Save", command=self._save).pack(side="right")

    def _reset(self) -> None:
        self.var_w.set("62.70")
        self.var_h.set("87.60")
        self.var_gap.set("0.50")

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
        self.parent_app.refresh_preview()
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
        self.geometry(self.config.window_geometry or "1440x900")
        self.minsize(1180, 740)

        self.template: Optional[LoadedTemplate] = None
        self.cards: list[CardItem] = []
        self.foil_sheets: set[int] = set()  # 0-based sheet indices marked as FOIL
        self.current_sheet_idx: int = 0
        self.preview_side: PreviewSide = "front"
        self.selected_global_idx: Optional[int] = None
        self.current_hitboxes: list[PreviewHitbox] = []
        self.thumb_cache = ThumbnailCache()
        self._is_exporting = False

        # Performance caches for instant selection & card reordering
        self._preview_tk_img: Optional[ImageTk.PhotoImage] = None
        self._last_preview_key: Optional[tuple] = None
        self._default_back_ctk_img: Optional[ctk.CTkImage] = None
        self._insp_front_ctk_img: Optional[ctk.CTkImage] = None
        self._insp_back_ctk_img: Optional[ctk.CTkImage] = None
        self._mini_thumb_cache: dict[str, ImageTk.PhotoImage] = {}
        self._list_rows: list[tuple[tk.Frame, tk.Label, tk.Label, tk.Button, tk.Button]] = []

        self._build_ui()
        self._sync_settings_to_ui()
        self._update_default_back_thumb()
        self._refresh_all()

        # Fast keyboard shortcuts for sheet paging and card reordering
        self.bind("<Prior>", lambda _e: self._on_prev_sheet())
        self.bind("<Next>", lambda _e: self._on_next_sheet())
        self.bind("<Control-Up>", lambda _e: self._on_move_selected(-1))
        self.bind("<Control-Down>", lambda _e: self._on_move_selected(1))

        self.protocol("WM_DELETE_WINDOW", self._on_close)

        # Auto-load saved Cricut template PDF if present
        if self.config.template_pdf_path and Path(self.config.template_pdf_path).is_file():
            self._load_template_async(self.config.template_pdf_path, silent_error=True)

    # ------------------------------------------------------------------ UI Construction
    def _build_ui(self) -> None:
        self.grid_rowconfigure(1, weight=1)
        self.grid_columnconfigure(0, weight=0)  # Left sidebar
        self.grid_columnconfigure(1, weight=1)  # Center preview
        self.grid_columnconfigure(2, weight=0)  # Right inspector & export

        self._build_topbar()
        self._build_left_sidebar()
        self._build_center_preview()
        self._build_right_panel()

    def _build_topbar(self) -> None:
        bar = ctk.CTkFrame(self, height=58, corner_radius=0)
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
        self.lbl_template_status.pack(side="left", padx=(6, 8))

        self.lbl_trim_count = ctk.CTkLabel(
            status_box,
            text="Auto-Trimmed: 0 cards",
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
            text="Export 7-Card Cricut SVG Template",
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
        left = ctk.CTkFrame(self, width=300, corner_radius=0)
        left.grid(row=1, column=0, sticky="nsew", padx=(0, 2), pady=(2, 0))
        left.grid_propagate(False)
        left.grid_rowconfigure(3, weight=1)
        left.grid_columnconfigure(0, weight=1)

        # Deck action buttons
        deck_ctrl = ctk.CTkFrame(left, fg_color="transparent")
        deck_ctrl.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 6))
        deck_ctrl.grid_columnconfigure((0, 1), weight=1)

        ctk.CTkButton(
            deck_ctrl, text="Load Card Folder...", command=self._on_load_folder
        ).grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))

        self.btn_import_pdf = ctk.CTkButton(
            deck_ctrl,
            text="Import Cards from PDF...",
            fg_color="#7c3aed",
            hover_color="#6d28d9",
            command=self._on_import_cards_pdf,
        )
        self.btn_import_pdf.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 6))

        ctk.CTkButton(
            deck_ctrl, text="+ Add Images", fg_color="gray32", command=self._on_add_images
        ).grid(row=2, column=0, sticky="ew", padx=(0, 3))

        ctk.CTkButton(
            deck_ctrl, text="+ Empty Slot", fg_color="gray32", command=self._on_add_empty_slot
        ).grid(row=2, column=1, sticky="ew", padx=(3, 0))

        # Default Card Back panel
        back_box = ctk.CTkFrame(left, corner_radius=8)
        back_box.grid(row=1, column=0, sticky="ew", padx=12, pady=6)
        back_box.grid_columnconfigure(1, weight=1)

        self.lbl_default_back_thumb = ctk.CTkLabel(
            back_box, text="No\nBack", width=46, height=64, fg_color="gray22", corner_radius=4
        )
        self.lbl_default_back_thumb.grid(row=0, column=0, rowspan=2, padx=8, pady=8)

        ctk.CTkLabel(
            back_box, text="Default Upright Card Back", font=ctk.CTkFont(size=12, weight="bold")
        ).grid(row=0, column=1, sticky="sw", padx=(0, 8), pady=(8, 0))

        self.lbl_default_back_name = ctk.CTkLabel(
            back_box,
            text="Not selected",
            font=ctk.CTkFont(size=11),
            text_color="gray70",
            anchor="w",
        )
        self.lbl_default_back_name.grid(row=1, column=1, sticky="nw", padx=(0, 8))

        ctk.CTkButton(
            back_box,
            text="Pick Default Back...",
            height=26,
            fg_color="gray35",
            command=self._on_pick_default_back,
        ).grid(row=2, column=0, columnspan=2, sticky="ew", padx=8, pady=(0, 8))

        # Deck List Header
        hdr = ctk.CTkFrame(left, fg_color="transparent")
        hdr.grid(row=2, column=0, sticky="ew", padx=12, pady=(6, 2))
        self.lbl_deck_summary = ctk.CTkLabel(
            hdr, text="Deck Cards (0)", font=ctk.CTkFont(size=13, weight="bold")
        )
        self.lbl_deck_summary.pack(side="left")

        ctk.CTkButton(
            hdr,
            text="Clear All",
            width=66,
            height=24,
            fg_color="#7f1d1d",
            hover_color="#991b1b",
            command=self._on_clear_deck,
        ).pack(side="right")

        # Scrollable Upright Card List
        self.card_list_frame = ctk.CTkScrollableFrame(left, corner_radius=8)
        self.card_list_frame.grid(row=3, column=0, sticky="nsew", padx=12, pady=(4, 12))
        self.card_list_frame.grid_columnconfigure(0, weight=1)

    def _build_center_preview(self) -> None:
        center = ctk.CTkFrame(self, fg_color="transparent")
        center.grid(row=1, column=1, sticky="nsew", padx=8, pady=8)
        center.grid_rowconfigure(1, weight=1)
        center.grid_columnconfigure(0, weight=1)

        # Navigation & Front/Back Toggle Bar
        nav = ctk.CTkFrame(center, height=44)
        nav.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        nav.grid_columnconfigure(1, weight=1)

        pager = ctk.CTkFrame(nav, fg_color="transparent")
        pager.grid(row=0, column=0, padx=10, pady=6, sticky="w")

        self.btn_prev_sheet = ctk.CTkButton(
            pager, text="◀ Prev", width=72, command=self._on_prev_sheet
        )
        self.btn_prev_sheet.pack(side="left", padx=(0, 8))

        self.lbl_sheet_info = ctk.CTkLabel(
            pager, text="Sheet 1 of 1", font=ctk.CTkFont(size=13, weight="bold")
        )
        self.lbl_sheet_info.pack(side="left", padx=4)

        self.btn_next_sheet = ctk.CTkButton(
            pager, text="Next ▶", width=72, command=self._on_next_sheet
        )
        self.btn_next_sheet.pack(side="left", padx=(8, 12))

        self.btn_toggle_foil = ctk.CTkButton(
            pager,
            text="☆ Mark Sheet as FOIL",
            width=150,
            fg_color="gray32",
            hover_color="#a16207",
            command=self._on_toggle_current_sheet_foil,
        )
        self.btn_toggle_foil.pack(side="left")

        self.seg_side = ctk.CTkSegmentedButton(
            nav,
            values=["Front View", "Back View"],
            command=self._on_toggle_side,
        )
        self.seg_side.set("Front View")
        self.seg_side.grid(row=0, column=2, padx=10, pady=6, sticky="e")

        # Interactive Sheet Canvas
        canvas_wrap = ctk.CTkFrame(center, corner_radius=10, fg_color=("#e5e7eb", "#18181b"))
        canvas_wrap.grid(row=1, column=0, sticky="nsew")
        canvas_wrap.grid_rowconfigure(0, weight=1)
        canvas_wrap.grid_columnconfigure(0, weight=1)

        self.preview_canvas = tk.Canvas(
            canvas_wrap,
            bg="#18181b",
            highlightthickness=0,
            cursor="hand2",
        )
        self.preview_canvas.grid(row=0, column=0, sticky="nsew", padx=8, pady=8)
        self.preview_canvas.bind("<Button-1>", self._on_canvas_left_click)
        self.preview_canvas.bind("<Button-3>", self._on_canvas_right_click)
        self.preview_canvas.bind("<Configure>", self._on_canvas_resize)
        self.preview_canvas.bind("<MouseWheel>", self._on_canvas_mousewheel)
        self.preview_canvas.bind("<Button-4>", lambda _e: self._on_prev_sheet())
        self.preview_canvas.bind("<Button-5>", lambda _e: self._on_next_sheet())

        self._preview_origin_x = 0
        self._preview_origin_y = 0
        self._resize_after_id: Optional[str] = None
        self._last_wheel_time: float = 0.0

        # Context menu for right-clicking a card on the preview
        self.slot_menu = tk.Menu(self, tearoff=0)
        self.slot_menu.add_command(label="Use Default Back", command=self._on_use_default_back)
        self.slot_menu.add_command(label="Assign Custom Back...", command=self._on_assign_custom_back)
        self.slot_menu.add_separator()
        self.slot_menu.add_command(
            label="Bleed: Auto (Global)", command=lambda: self._set_selected_bleed("auto")
        )
        self.slot_menu.add_command(
            label="Bleed: Force Trim", command=lambda: self._set_selected_bleed("force_trim")
        )
        self.slot_menu.add_command(
            label="Bleed: No Trim", command=lambda: self._set_selected_bleed("no_trim")
        )
        self.slot_menu.add_separator()
        self.slot_menu.add_command(label="Duplicate Card", command=self._on_duplicate_selected)
        self.slot_menu.add_command(label="Move Earlier (Ctrl+↑)", command=lambda: self._on_move_selected(-1))
        self.slot_menu.add_command(label="Move Later (Ctrl+↓)", command=lambda: self._on_move_selected(1))
        self.slot_menu.add_command(label="Move to Sheet #...", command=self._on_move_to_sheet)
        self.slot_menu.add_separator()
        self.slot_menu.add_command(label="Clear Slot (Make Empty)", command=self._on_clear_selected_slot)
        self.slot_menu.add_command(label="Remove Card", command=self._on_remove_selected)

        # Helpful hint below canvas
        ctk.CTkLabel(
            center,
            text="Click any card to inspect or assign a double-sided back (DFC). Right-click for quick actions.",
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
        self.lbl_insp_front = ctk.CTkLabel(
            f_col, text="—", width=115, height=160, fg_color="gray20", corner_radius=6
        )
        self.lbl_insp_front.pack(pady=(2, 0))

        b_col = ctk.CTkFrame(thumbs, fg_color="transparent")
        b_col.grid(row=0, column=1, padx=4)
        self.lbl_insp_back_hdr = ctk.CTkLabel(
            b_col, text="Back (Default)", font=ctk.CTkFont(size=11, weight="bold")
        )
        self.lbl_insp_back_hdr.pack()
        self.lbl_insp_back = ctk.CTkLabel(
            b_col, text="—", width=115, height=160, fg_color="gray20", corner_radius=6
        )
        self.lbl_insp_back.pack(pady=(2, 0))

        self.lbl_insp_meta = ctk.CTkLabel(
            insp, text="", font=ctk.CTkFont(size=11), text_color="gray70", justify="left"
        )
        self.lbl_insp_meta.grid(row=3, column=0, sticky="w", padx=10, pady=(0, 6))

        # Double-sided back controls
        dfc_row = ctk.CTkFrame(insp, fg_color="transparent")
        dfc_row.grid(row=4, column=0, sticky="ew", padx=10, pady=(0, 6))
        dfc_row.grid_columnconfigure((0, 1), weight=1)

        self.btn_use_default_back = ctk.CTkButton(
            dfc_row,
            text="Use Default Back",
            height=28,
            fg_color="gray35",
            command=self._on_use_default_back,
        )
        self.btn_use_default_back.grid(row=0, column=0, sticky="ew", padx=(0, 3))

        self.btn_assign_custom_back = ctk.CTkButton(
            dfc_row,
            text="Assign Custom Back...",
            height=28,
            fg_color="#a21caf",
            hover_color="#86198f",
            command=self._on_assign_custom_back,
        )
        self.btn_assign_custom_back.grid(row=0, column=1, sticky="ew", padx=(3, 0))

        # Per-card bleed mode
        bleed_row = ctk.CTkFrame(insp, fg_color="transparent")
        bleed_row.grid(row=5, column=0, sticky="ew", padx=10, pady=(2, 6))
        ctk.CTkLabel(bleed_row, text="Card Bleed:", font=ctk.CTkFont(size=12)).pack(side="left")
        self.seg_card_bleed = ctk.CTkSegmentedButton(
            bleed_row,
            values=["Auto", "Force Trim", "No Trim"],
            command=self._on_card_bleed_changed,
        )
        self.seg_card_bleed.set("Auto")
        self.seg_card_bleed.pack(side="right")

        # Card slot quick actions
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
            act_row, text="Remove", height=26, fg_color="#991b1b", hover_color="#b91c1c", command=self._on_remove_selected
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

        # Back Nudge X / Y & Bleed Expand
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

        ctk.CTkLabel(align, text="Back Bleed Expand (mm):").grid(row=5, column=0, sticky="w", padx=10, pady=3)
        self.var_back_expand = tk.StringVar(value="1.0")
        ent_exp = ctk.CTkEntry(align, textvariable=self.var_back_expand, width=90)
        ent_exp.grid(row=5, column=1, sticky="e", padx=10, pady=3)
        ent_exp.bind("<FocusOut>", lambda _e: self._on_settings_changed())
        ent_exp.bind("<Return>", lambda _e: self._on_settings_changed())

        # Feature 5: Auto-Trim Baked-In Bleed
        self.var_auto_trim = tk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            align,
            text="Auto-Trim Baked-In Bleed (MPC > 0.725)",
            variable=self.var_auto_trim,
            command=self._on_settings_changed,
        ).grid(row=6, column=0, columnspan=2, sticky="w", padx=10, pady=(10, 4))

        ctk.CTkLabel(align, text="Manual Trim Override (mm):").grid(row=7, column=0, sticky="w", padx=10, pady=(3, 10))
        self.var_manual_trim = tk.StringVar(value="0.0")
        ent_mt = ctk.CTkEntry(align, textvariable=self.var_manual_trim, width=90)
        ent_mt.grid(row=7, column=1, sticky="e", padx=10, pady=(3, 10))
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
        ctk.CTkButton(out_row, text="Browse", width=68, command=self._on_pick_output_dir).grid(
            row=0, column=1
        )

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
        self.var_back_expand.set(f"{self.config.back_bleed_expand_mm:.2f}")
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
        self.config.back_bleed_expand_mm = max(
            0.0, _safe_float(self.var_back_expand, self.config.back_bleed_expand_mm)
        )
        self.config.auto_trim_bleed = bool(self.var_auto_trim.get())
        self.config.manual_trim_mm = max(
            0.0, _safe_float(self.var_manual_trim, self.config.manual_trim_mm)
        )
        self.config.export_pngs = bool(self.var_export_pngs.get())
        self.config.save()

        self._update_trim_counter()
        self._update_inspector()
        self.refresh_preview()

    # ------------------------------------------------------------------ Feature 1: Master SVG
    def _on_export_master_svg(self) -> None:
        dest = filedialog.asksaveasfilename(
            title="Save 7-Card Cricut Master SVG",
            initialfile="cricut_7card_master.svg",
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
                f"Expected Dimensions in Cricut Design Space:\n"
                f"  Width:  {res.width_in:.2f} in  ({res.width_mm:.2f} mm)\n"
                f"  Height: {res.height_in:.2f} in  ({res.height_mm:.2f} mm)\n\n"
                "Verify these exact Width x Height numbers in Cricut Design Space,\n"
                "set to Print Then Cut, and print to 'Microsoft Print to PDF'\n"
                "to create your reusable cricut_template.pdf.",
            )
        except Exception as exc:
            messagebox.showerror("SVG Export Failed", str(exc))

    # ------------------------------------------------------------------ Feature 2: Template PDF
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
            text="Detecting 7 boxes @ 600 DPI...", fg_color=("#2563eb", "#1d4ed8")
        )

        def _worker() -> None:
            try:
                loaded = load_cricut_template(pdf_path)
                self.after(0, lambda: self._on_template_loaded(loaded))
            except Exception as exc:
                self.after(0, lambda: self._on_template_failed(str(exc), silent_error))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_template_loaded(self, loaded: LoadedTemplate) -> None:
        self.template = loaded
        self.config.template_pdf_path = str(loaded.pdf_path)
        self.config.save()
        self.lbl_template_status.configure(
            text=f"Template Ready: {loaded.pdf_path.name} (7 slots @ {loaded.dpi} DPI)",
            fg_color=("#15803d", "#166534"),
        )
        self.refresh_preview()

    def _on_template_failed(self, err_msg: str, silent: bool) -> None:
        self.lbl_template_status.configure(
            text="No Template PDF Loaded", fg_color=("#d97706", "#92400e")
        )
        if not silent:
            messagebox.showerror("Template Detection Error", err_msg)

    # ------------------------------------------------------------------ Feature 3: Deck Management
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

        self.cards = [CardItem(image_path=str(p)) for p in files]
        self.current_sheet_idx = 0
        self.selected_global_idx = 0 if self.cards else None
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
        for p in paths:
            self.cards.append(CardItem(image_path=p))
        if self.selected_global_idx is None and self.cards:
            self.selected_global_idx = 0
        self._refresh_all()

    def _on_files_dropped(self, event: tk.Event) -> None:
        raw_data = getattr(event, "data", "")
        if not raw_data:
            return
        try:
            paths = list(self.tk.splitlist(raw_data))
        except Exception:
            paths = [raw_data]

        added = 0
        pdf_files: list[str] = []
        for raw_p in paths:
            p = Path(raw_p)
            if p.is_dir():
                imgs = sorted(
                    [f for f in p.iterdir() if f.is_file() and f.suffix.lower() in SUPPORTED_IMAGE_EXTS],
                    key=_natural_sort_key,
                )
                for img_f in imgs:
                    self.cards.append(CardItem(image_path=str(img_f)))
                    added += 1
            elif p.is_file() and p.suffix.lower() in SUPPORTED_IMAGE_EXTS:
                self.cards.append(CardItem(image_path=str(p)))
                added += 1
            elif p.is_file() and p.suffix.lower() == ".pdf":
                pdf_files.append(str(p))

        if added:
            if self.selected_global_idx is None and self.cards:
                self.selected_global_idx = 0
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
            messagebox.showwarning(
                "No Cards Found",
                "Could not detect any card images inside the selected PDF(s).",
            )
            return

        for p in card_paths:
            self.cards.append(CardItem(image_path=p))
        if self.selected_global_idx is None and self.cards:
            self.selected_global_idx = 0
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

    def _on_add_empty_slot(self) -> None:
        self.cards.append(CardItem(image_path=None))
        self.selected_global_idx = len(self.cards) - 1
        self.current_sheet_idx = self.selected_global_idx // CARDS_PER_SHEET
        self._refresh_all()

    def _on_clear_deck(self) -> None:
        if not self.cards:
            return
        if not messagebox.askyesno("Clear Deck", "Remove all cards from the current deck?"):
            return
        self.cards.clear()
        self.foil_sheets.clear()
        self.current_sheet_idx = 0
        self.selected_global_idx = None
        self._last_preview_key = None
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
        self._last_preview_key = None
        self._update_default_back_thumb()
        self._update_inspector()
        self.refresh_preview()

    def _update_default_back_thumb(self) -> None:
        p = self.config.default_back_path
        if p and Path(p).is_file():
            try:
                img = load_upright_rgb(p)
                img.thumbnail((46, 64), Image.Resampling.BILINEAR)
                self._default_back_ctk_img = ctk.CTkImage(light_image=img, dark_image=img, size=img.size)
                self.lbl_default_back_thumb.configure(image=self._default_back_ctk_img, text="")
                self.lbl_default_back_name.configure(text=Path(p).name)
                return
            except Exception:
                pass
        self._default_back_ctk_img = None
        self.lbl_default_back_thumb.configure(image=None, text="No\nBack")
        self.lbl_default_back_name.configure(text="Not selected")

    # ------------------------------------------------------------------ Foil Sheet Toggle
    def _on_toggle_current_sheet_foil(self) -> None:
        idx = self.current_sheet_idx
        if idx in self.foil_sheets:
            self.foil_sheets.remove(idx)
        else:
            self.foil_sheets.add(idx)
        self._last_preview_key = None
        self._update_foil_status_ui()
        # Update only the 7 rows belonging to this sheet (instant, no full rebuild!)
        start = idx * CARDS_PER_SHEET
        for i in range(start, min(len(self.cards), start + CARDS_PER_SHEET)):
            self._refresh_single_list_row(i)
        self.refresh_preview()

    def _update_foil_status_ui(self) -> None:
        num_sheets = len(chunk_deck_into_sheets(self.cards))
        self.foil_sheets = {i for i in self.foil_sheets if 0 <= i < num_sheets}
        is_curr_foil = self.current_sheet_idx in self.foil_sheets

        if is_curr_foil:
            self.btn_toggle_foil.configure(
                text="★ FOIL Sheet (On)",
                fg_color="#ca8a04",
                hover_color="#a16207",
            )
        else:
            self.btn_toggle_foil.configure(
                text="☆ Mark Sheet as FOIL",
                fg_color="gray32",
                hover_color="#a16207",
            )

        if self.foil_sheets:
            nums = ", ".join(f"P{i + 1}" for i in sorted(self.foil_sheets))
            self.lbl_foil_count.configure(
                text=f"★ Foil Sheets: {len(self.foil_sheets)} ({nums})",
                fg_color="#ca8a04",
            )
        else:
            self.lbl_foil_count.configure(
                text="Foil Sheets: 0",
                fg_color=("gray45", "gray30"),
            )

    # ------------------------------------------------------------------ Card Selection & Actions
    def _get_selected_card(self) -> Optional[CardItem]:
        if self.selected_global_idx is None:
            return None
        if 0 <= self.selected_global_idx < len(self.cards):
            return self.cards[self.selected_global_idx]
        return None

    def _select_global_index(self, idx: int) -> None:
        """O(1) instant card selection — updates 2 list rows and canvas selection box with zero rebuilds."""
        if not (0 <= idx < len(self.cards)):
            return
        old_idx = self.selected_global_idx
        old_sheet = self.current_sheet_idx
        self.selected_global_idx = idx
        self.current_sheet_idx = idx // CARDS_PER_SHEET

        if old_idx is not None and old_idx != idx:
            self._style_list_row(old_idx)
        self._style_list_row(idx)

        self._update_inspector()
        if self.current_sheet_idx != old_sheet:
            self._update_foil_status_ui()
            self.refresh_preview()
        else:
            self._draw_selection_overlay()

    def _on_use_default_back(self) -> None:
        card = self._get_selected_card()
        if card is None or self.selected_global_idx is None:
            return
        card.custom_back_path = None
        self._last_preview_key = None
        self._update_trim_counter()
        self._update_deck_summary()
        self._refresh_single_list_row(self.selected_global_idx)
        self._update_inspector()
        self.refresh_preview()

    def _on_assign_custom_back(self) -> None:
        card = self._get_selected_card()
        if card is None or card.is_empty or self.selected_global_idx is None:
            messagebox.showinfo("No Card Selected", "Select a non-empty card slot first.")
            return
        path = filedialog.askopenfilename(
            title=f"Select Upright Custom Back for {card.display_name}",
            filetypes=[("Image Files", "*.png *.jpg *.jpeg *.webp *.bmp *.tif *.tiff")],
        )
        if not path:
            return
        card.custom_back_path = path
        self._last_preview_key = None
        self._update_trim_counter()
        self._update_deck_summary()
        self._refresh_single_list_row(self.selected_global_idx)
        self._update_inspector()
        self.refresh_preview()

    def _set_selected_bleed(self, mode: BleedMode) -> None:
        card = self._get_selected_card()
        if card is None or self.selected_global_idx is None:
            return
        card.bleed_mode = mode
        self._last_preview_key = None
        self._update_trim_counter()
        self._refresh_single_list_row(self.selected_global_idx)
        self._update_inspector()
        self.refresh_preview()

    def _on_card_bleed_changed(self, value: str) -> None:
        mapping: dict[str, BleedMode] = {
            "Auto": "auto",
            "Force Trim": "force_trim",
            "No Trim": "no_trim",
        }
        self._set_selected_bleed(mapping.get(value, "auto"))

    def _on_duplicate_selected(self) -> None:
        if self.selected_global_idx is None or not (0 <= self.selected_global_idx < len(self.cards)):
            return
        dup = self.cards[self.selected_global_idx].duplicate()
        insert_at = self.selected_global_idx + 1
        self.cards.insert(insert_at, dup)
        self.selected_global_idx = insert_at
        self.current_sheet_idx = insert_at // CARDS_PER_SHEET
        self._last_preview_key = None
        self._refresh_all()

    def _on_move_selected(self, delta: int) -> None:
        """O(1) instant adjacent card swap — updates only the 2 swapped list rows in-place."""
        if self.selected_global_idx is None:
            return
        idx = self.selected_global_idx
        new_idx = idx + delta
        if not (0 <= new_idx < len(self.cards)):
            return
        self.cards[idx], self.cards[new_idx] = self.cards[new_idx], self.cards[idx]
        self.selected_global_idx = new_idx
        self.current_sheet_idx = new_idx // CARDS_PER_SHEET
        self._last_preview_key = None

        self._refresh_single_list_row(idx)
        self._refresh_single_list_row(new_idx)
        self._update_foil_status_ui()
        self._update_inspector()
        self.refresh_preview()

    def _on_move_to_sheet(self) -> None:
        """Quickly move the selected card directly to any target sheet (e.g. a FOIL sheet)."""
        if self.selected_global_idx is None or not (0 <= self.selected_global_idx < len(self.cards)):
            return
        num_sheets = len(chunk_deck_into_sheets(self.cards))
        foil_hint = ""
        if self.foil_sheets:
            foil_nums = ", ".join(str(i + 1) for i in sorted(self.foil_sheets))
            foil_hint = f"\n(FOIL sheets: {foil_nums})"
        target = simpledialog.askinteger(
            "Move Card to Sheet",
            f"Enter destination Sheet # (1 to {num_sheets}):{foil_hint}",
            minvalue=1,
            maxvalue=num_sheets,
            initialvalue=self.current_sheet_idx + 1,
            parent=self,
        )
        if target is None:
            return
        card = self.cards.pop(self.selected_global_idx)
        dest_idx = min((target - 1) * CARDS_PER_SHEET, len(self.cards))
        self.cards.insert(dest_idx, card)
        self.selected_global_idx = dest_idx
        self.current_sheet_idx = dest_idx // CARDS_PER_SHEET
        self._last_preview_key = None
        self._refresh_all()

    def _on_clear_selected_slot(self) -> None:
        card = self._get_selected_card()
        if card is None or self.selected_global_idx is None:
            return
        card.image_path = None
        card.custom_back_path = None
        self._last_preview_key = None
        self._update_trim_counter()
        self._update_deck_summary()
        self._refresh_single_list_row(self.selected_global_idx)
        self._update_inspector()
        self.refresh_preview()

    def _on_remove_selected(self) -> None:
        if self.selected_global_idx is None or not (0 <= self.selected_global_idx < len(self.cards)):
            return
        self.cards.pop(self.selected_global_idx)
        if not self.cards:
            self.selected_global_idx = None
            self.current_sheet_idx = 0
        else:
            self.selected_global_idx = min(self.selected_global_idx, len(self.cards) - 1)
            self.current_sheet_idx = self.selected_global_idx // CARDS_PER_SHEET
        self._last_preview_key = None
        self._refresh_all()

    # ------------------------------------------------------------------ Preview & Navigation
    def _on_prev_sheet(self) -> None:
        if self.current_sheet_idx > 0:
            self.current_sheet_idx -= 1
            self._update_foil_status_ui()
            self.refresh_preview()

    def _on_next_sheet(self) -> None:
        sheets = chunk_deck_into_sheets(self.cards)
        if self.current_sheet_idx < len(sheets) - 1:
            self.current_sheet_idx += 1
            self._update_foil_status_ui()
            self.refresh_preview()

    def _on_canvas_mousewheel(self, event: tk.Event) -> None:
        """Scroll mouse wheel over the sheet preview to flip between sheets."""
        import time

        now = time.monotonic()
        if now - self._last_wheel_time < 0.06:
            return
        self._last_wheel_time = now
        delta = getattr(event, "delta", 0)
        if delta < 0:
            self._on_next_sheet()
        elif delta > 0:
            self._on_prev_sheet()

    def _on_toggle_side(self, val: str) -> None:
        self.preview_side = "back" if val == "Back View" else "front"
        self.refresh_preview()

    def _hit_test_slot(self, canvas_x: int, canvas_y: int) -> Optional[int]:
        px = canvas_x - self._preview_origin_x
        py = canvas_y - self._preview_origin_y
        for hb in self.current_hitboxes:
            if hb.x0 <= px <= hb.x1 and hb.y0 <= py <= hb.y1:
                return hb.slot_index
        return None

    def _select_slot_on_current_sheet(self, slot_idx: int) -> bool:
        global_idx = self.current_sheet_idx * CARDS_PER_SHEET + slot_idx
        if global_idx < len(self.cards):
            self._select_global_index(global_idx)
            return True
        return False

    def _on_canvas_left_click(self, event: tk.Event) -> None:
        slot_idx = self._hit_test_slot(event.x, event.y)
        if slot_idx is not None:
            self._select_slot_on_current_sheet(slot_idx)

    def _on_canvas_right_click(self, event: tk.Event) -> None:
        slot_idx = self._hit_test_slot(event.x, event.y)
        if slot_idx is not None and self._select_slot_on_current_sheet(slot_idx):
            try:
                self.slot_menu.tk_popup(event.x_root, event.y_root)
            finally:
                self.slot_menu.grab_release()

    def _on_canvas_resize(self, _event: tk.Event) -> None:
        if self._resize_after_id is not None:
            self.after_cancel(self._resize_after_id)
        self._resize_after_id = self.after(60, self.refresh_preview)

    def _draw_selection_overlay(self) -> None:
        """Draw the cyan selection box directly on the Tk canvas (0 ms, no PIL re-render)."""
        self.preview_canvas.delete("sel_box")
        if self.selected_global_idx is None:
            return
        if self.selected_global_idx // CARDS_PER_SHEET != self.current_sheet_idx:
            return
        slot_idx = self.selected_global_idx % CARDS_PER_SHEET
        for hb in self.current_hitboxes:
            if hb.slot_index == slot_idx:
                self.preview_canvas.create_rectangle(
                    self._preview_origin_x + hb.x0 - 2,
                    self._preview_origin_y + hb.y0 - 2,
                    self._preview_origin_x + hb.x1 + 2,
                    self._preview_origin_y + hb.y1 + 2,
                    outline="#00b4ff",
                    width=3,
                    tags="sel_box",
                )
                break

    def refresh_preview(self) -> None:
        sheets = chunk_deck_into_sheets(self.cards)
        self.current_sheet_idx = max(0, min(self.current_sheet_idx, len(sheets) - 1))
        sheet_cards = sheets[self.current_sheet_idx]
        is_foil = self.current_sheet_idx in self.foil_sheets

        foil_lbl = "  ★ FOIL" if is_foil else ""
        self.lbl_sheet_info.configure(text=f"Sheet {self.current_sheet_idx + 1} of {len(sheets)}{foil_lbl}")
        self.btn_prev_sheet.configure(state="normal" if self.current_sheet_idx > 0 else "disabled")
        self.btn_next_sheet.configure(
            state="normal" if self.current_sheet_idx < len(sheets) - 1 else "disabled"
        )

        cw = max(300, self.preview_canvas.winfo_width())
        ch = max(400, self.preview_canvas.winfo_height())
        avail_h = max(320, ch - 16)
        avail_w = max(240, cw - 16)
        target_h = min(avail_h, int(avail_w * (11.0 / 8.5)))

        sheet_sig = tuple(
            (c.image_path, c.custom_back_path, c.bleed_mode) if c else None for c in sheet_cards
        )
        preview_key = (
            self.current_sheet_idx,
            self.preview_side,
            target_h,
            is_foil,
            sheet_sig,
            self.template.pdf_path if self.template else None,
            self.config.default_back_path,
            self.config.flip_mode,
            self.config.back_x_offset_mm,
            self.config.back_y_offset_mm,
            self.config.back_bleed_expand_mm,
            self.config.auto_trim_bleed,
            self.config.manual_trim_mm,
            self.config.card_width_mm,
            self.config.card_height_mm,
            self.config.card_gap_mm,
        )

        if preview_key != self._last_preview_key:
            rendered = render_sheet_preview(
                template=self.template,
                sheet_cards=sheet_cards,
                config=self.config,
                side=self.preview_side,
                selected_slot_index=None,  # Drawn directly on tk.Canvas for 0ms clicks!
                preview_height=target_h,
                thumb_cache=self.thumb_cache,
                is_foil=is_foil,
            )
            self.current_hitboxes = rendered.hitboxes
            self._preview_tk_img = ImageTk.PhotoImage(rendered.image)
            self._last_preview_key = preview_key

            self.preview_canvas.delete("all")
            self._preview_origin_x = max(0, (cw - rendered.image.width) // 2)
            self._preview_origin_y = max(0, (ch - rendered.image.height) // 2)
            self.preview_canvas.create_image(
                self._preview_origin_x,
                self._preview_origin_y,
                anchor="nw",
                image=self._preview_tk_img,
                tags="sheet_img",
            )

        self._draw_selection_overlay()

    # ------------------------------------------------------------------ Fast Upright List & Inspector
    def _refresh_all(self) -> None:
        self._update_trim_counter()
        self._update_foil_status_ui()
        self._rebuild_card_list()
        self._update_inspector()
        self.refresh_preview()

    def _update_deck_summary(self) -> None:
        non_empty = sum(1 for c in self.cards if not c.is_empty)
        dfc_count = sum(1 for c in self.cards if c.is_dfc)
        self.lbl_deck_summary.configure(text=f"Deck: {non_empty} cards ({dfc_count} DFC)")

    def _update_trim_counter(self) -> None:
        count = 0
        for card in self.cards:
            if card.is_empty:
                continue
            if will_card_be_trimmed(
                card.image_path,
                card.bleed_mode,
                self.config.auto_trim_bleed,
                self.config.manual_trim_mm,
            ):
                count += 1
            if card.is_dfc and will_card_be_trimmed(
                card.custom_back_path,
                card.bleed_mode,
                self.config.auto_trim_bleed,
                self.config.manual_trim_mm,
            ):
                count += 1
        self.lbl_trim_count.configure(text=f"Auto-Trimmed: {count} image(s)")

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

    def _row_colors(self, idx: int) -> tuple[str, str]:
        """Return (bg_hex, fg_hex) for a deck list row based on selection and FOIL status."""
        if idx == self.selected_global_idx:
            return ("#1e3a8a", "#ffffff")
        sheet_idx = idx // CARDS_PER_SHEET
        if sheet_idx in self.foil_sheets:
            return ("#3a2e0c", "#fde68a")
        return ("#26262b", "#e4e4e7")

    def _format_row_text(self, idx: int) -> str:
        card = self.cards[idx]
        sheet_idx = idx // CARDS_PER_SHEET
        sheet_num = sheet_idx + 1
        slot_num = idx % CARDS_PER_SHEET + 1
        foil_prefix = "★" if sheet_idx in self.foil_sheets else ""

        badges = []
        if card.is_dfc:
            badges.append("[DFC]")
        if not card.is_empty and will_card_be_trimmed(
            card.image_path,
            card.bleed_mode,
            self.config.auto_trim_bleed,
            self.config.manual_trim_mm,
        ):
            badges.append("[TRIM]")
        badge_str = (" " + " ".join(badges)) if badges else ""
        return f"{foil_prefix}P{sheet_num}-S{slot_num}  {card.display_name[:20]}{badge_str}"

    def _style_list_row(self, idx: int) -> None:
        """Update only the background/font weight of a single row (O(1), < 0.2 ms)."""
        if not (0 <= idx < len(self._list_rows)):
            return
        row, lbl_t, lbl_n, _btn_dup, _btn_del = self._list_rows[idx]
        bg, fg = self._row_colors(idx)
        is_sel = idx == self.selected_global_idx
        row.configure(bg=bg)
        lbl_t.configure(bg=bg)
        lbl_n.configure(bg=bg, fg=fg, font=("Segoe UI", 9, "bold" if is_sel else "normal"))

    def _refresh_single_list_row(self, idx: int) -> None:
        """Update thumbnail, text, and colors of one row in-place without rebuilding the list."""
        if not (0 <= idx < len(self._list_rows)) or not (0 <= idx < len(self.cards)):
            return
        card = self.cards[idx]
        row, lbl_t, lbl_n, _btn_dup, _btn_del = self._list_rows[idx]
        bg, fg = self._row_colors(idx)
        is_sel = idx == self.selected_global_idx

        row.configure(bg=bg)
        photo = self._get_mini_thumb(card.image_path) if not card.is_empty else None
        if photo is not None:
            lbl_t.configure(image=photo, text="", bg=bg)
        else:
            lbl_t.configure(image="", text="—" if card.is_empty else "?", bg=bg, fg="#9ca3af")

        lbl_n.configure(
            text=self._format_row_text(idx),
            bg=bg,
            fg=fg,
            font=("Segoe UI", 9, "bold" if is_sel else "normal"),
        )

    def _rebuild_card_list(self) -> None:
        """Build lightweight native Tk rows (100x faster than recreating hundreds of CTk canvases)."""
        for child in self.card_list_frame.winfo_children():
            child.destroy()
        self._list_rows.clear()
        self._update_deck_summary()

        if not self.cards:
            ctk.CTkLabel(
                self.card_list_frame,
                text="Load a folder of card images,\nimport a PDF, or click '+ Add Images'.",
                text_color="gray60",
                justify="center",
            ).grid(row=0, column=0, pady=30)
            return

        for idx, card in enumerate(self.cards):
            bg, fg = self._row_colors(idx)
            is_sel = idx == self.selected_global_idx

            row = tk.Frame(self.card_list_frame, bg=bg, bd=0, highlightthickness=0, cursor="hand2")
            row.grid(row=idx, column=0, sticky="ew", pady=1)
            row.grid_columnconfigure(1, weight=1)

            photo = self._get_mini_thumb(card.image_path) if not card.is_empty else None
            if photo is not None:
                lbl_t = tk.Label(row, image=photo, bg=bg, bd=0, width=30, height=40)
            else:
                lbl_t = tk.Label(
                    row,
                    text="—" if card.is_empty else "?",
                    bg=bg,
                    fg="#9ca3af",
                    bd=0,
                    width=4,
                    height=2,
                )
            lbl_t.grid(row=0, column=0, padx=(4, 5), pady=2)

            lbl_n = tk.Label(
                row,
                text=self._format_row_text(idx),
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
                command=lambda i=idx: (self._select_global_index(i), self._on_duplicate_selected()),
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
                command=lambda i=idx: (self._select_global_index(i), self._on_remove_selected()),
            )
            btn_del.grid(row=0, column=3, padx=(0, 4), pady=4)

            for w in (row, lbl_t, lbl_n):
                w.bind("<Button-1>", lambda _e, i=idx: self._select_global_index(i))

            self._list_rows.append((row, lbl_t, lbl_n, btn_dup, btn_del))

    def _update_inspector(self) -> None:
        card = self._get_selected_card()
        if card is None or self.selected_global_idx is None:
            self.lbl_insp_title.configure(text="Click any card in the preview or list")
            self.lbl_insp_front.configure(image=None, text="—")
            self.lbl_insp_back.configure(image=None, text="—")
            self.lbl_insp_back_hdr.configure(text="Back (Default)")
            self.lbl_insp_meta.configure(text="")
            self._insp_front_ctk_img = None
            self._insp_back_ctk_img = None
            return

        sheet_num = self.selected_global_idx // CARDS_PER_SHEET + 1
        slot_num = self.selected_global_idx % CARDS_PER_SHEET + 1
        self.lbl_insp_title.configure(text=f"Sheet {sheet_num} • Slot {slot_num}: {card.display_name}")

        # Front upright thumbnail
        if not card.is_empty and card.image_path and Path(card.image_path).is_file():
            f_img = self.thumb_cache.get_upright(card.image_path, max_side=240)
            if f_img is not None:
                ft = f_img.copy()
                ft.thumbnail((115, 160), Image.Resampling.LANCZOS)
                self._insp_front_ctk_img = ctk.CTkImage(light_image=ft, dark_image=ft, size=ft.size)
                self.lbl_insp_front.configure(image=self._insp_front_ctk_img, text="")
            try:
                w, h = get_upright_dimensions(card.image_path)
                ratio = w / float(h) if h else 0.0
                trimmed = will_card_be_trimmed(
                    card.image_path,
                    card.bleed_mode,
                    self.config.auto_trim_bleed,
                    self.config.manual_trim_mm,
                )
                self.lbl_insp_meta.configure(
                    text=f"Source: {w}x{h} px (ratio {ratio:.3f}) • Bleed Trim: {'YES' if trimmed else 'No'}"
                )
            except Exception:
                self.lbl_insp_meta.configure(text="")
        else:
            self._insp_front_ctk_img = None
            self.lbl_insp_front.configure(image=None, text="Empty")
            self.lbl_insp_meta.configure(text="Empty slot — skipped during export")

        # Back upright thumbnail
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
                bt.thumbnail((115, 160), Image.Resampling.LANCZOS)
                self._insp_back_ctk_img = ctk.CTkImage(light_image=bt, dark_image=bt, size=bt.size)
                self.lbl_insp_back.configure(image=self._insp_back_ctk_img, text="")
        else:
            self._insp_back_ctk_img = None
            self.lbl_insp_back.configure(image=None, text="No Back")

        # Per-card bleed segmented button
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
                "can align cards to Cricut's exact 7 boxes and 4 corner sensor marks.",
            )
            return

        if not any(not c.is_empty for c in self.cards):
            messagebox.showwarning("No Cards Loaded", "Add at least one card image before exporting.")
            return

        out_dir = self.var_output_dir.get().strip() or str(get_app_base_dir() / "output")
        self.config.output_dir = out_dir
        self.config.save()

        self._is_exporting = True
        self.btn_generate.configure(state="disabled", text="Generating 600 DPI PDFs...")
        self.progress_bar.set(0)
        self.lbl_export_status.configure(text="Starting 600 DPI export...")

        cards_snapshot = list(self.cards)
        foil_snapshot = set(self.foil_sheets)
        template_ref = self.template

        def _progress(step: int, total: int, msg: str) -> None:
            frac = step / float(max(1, total))
            self.after(0, lambda: self._update_export_progress(frac, msg))

        def _worker() -> None:
            try:
                res = export_deck_pdfs(
                    template=template_ref,
                    cards=cards_snapshot,
                    config=self.config,
                    output_dir=out_dir,
                    progress_cb=_progress,
                    foil_sheets=foil_snapshot,
                )
                self.after(0, lambda: self._on_export_complete(res))
            except Exception as exc:
                self.after(0, lambda: self._on_export_error(str(exc)))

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

        messagebox.showinfo(
            "600 DPI Export Complete",
            f"Exported {res.page_count} sheet(s) ({res.total_cards_placed} cards) at 600 DPI:\n\n"
            f"Fronts PDF: {res.fronts_pdf.name}\n"
            f"Backs PDF:  {res.backs_pdf.name}{foil_note}{png_note}\n\n"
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
