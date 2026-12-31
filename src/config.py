"""Persistent application configuration stored in config.json."""

from __future__ import annotations

import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

FlipMode = Literal["short_edge", "long_edge"]
BackBleedMode = Literal["extend", "scale"]


def get_app_base_dir() -> Path:
    """Return the folder beside the .exe when frozen with PyInstaller, else the project root."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


DEFAULT_CONFIG_PATH = get_app_base_dir() / "config.json"


@dataclass
class AppConfig:
    """User settings persisted between sessions."""

    template_pdf_path: str = ""
    default_back_path: str = ""
    output_dir: str = ""
    last_card_dir: str = ""

    # Feature 1: Master SVG geometry (mm)
    card_width_mm: float = 62.7
    card_height_mm: float = 87.6
    card_gap_mm: float = 0.4

    # Feature 4: Back-page alignment, back-specific bleed & reverse order
    flip_mode: FlipMode = "short_edge"  # "short_edge" (No-Rotate) or "long_edge" (Book Flip)
    back_x_offset_mm: float = 0.0
    back_y_offset_mm: float = 0.0
    back_bleed_enabled: bool = True
    back_bleed_expand_mm: float = 1.0
    back_bleed_mode: BackBleedMode = "extend"  # "extend" (border pad, 1:1 art) or "scale"
    reverse_backs: bool = True  # Output backs_600dpi.pdf in reverse page order (N -> 1)

    # Feature 5: Auto-bleed trim
    auto_trim_bleed: bool = True
    manual_trim_mm: float = 0.0  # > 0 overrides automatic ratio trim with fixed mm per side

    # Feature 6: Export options
    export_pngs: bool = False

    # UI preferences
    window_geometry: str = "1440x900"

    @classmethod
    def load(cls, path: Path | str = DEFAULT_CONFIG_PATH) -> "AppConfig":
        """Load config from JSON, falling back to defaults for missing/corrupt fields."""
        cfg_path = Path(path)
        if not cfg_path.is_file():
            return cls()
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return cls()
            valid_fields = {f.name for f in cls.__dataclass_fields__.values()}
            filtered = {k: v for k, v in raw.items() if k in valid_fields}
            cfg = cls(**filtered)
            if cfg.flip_mode not in ("short_edge", "long_edge"):
                cfg.flip_mode = "short_edge"
            if cfg.back_bleed_mode not in ("extend", "scale"):
                cfg.back_bleed_mode = "extend"
            return cfg
        except Exception:
            return cls()

    def save(self, path: Path | str = DEFAULT_CONFIG_PATH) -> None:
        """Persist current configuration to JSON."""
        cfg_path = Path(path)
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(
            json.dumps(asdict(self), indent=2, sort_keys=False),
            encoding="utf-8",
        )
