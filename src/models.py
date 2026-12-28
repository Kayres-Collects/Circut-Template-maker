"""Data models for deck cards, detected template slots, and geometry."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Optional

BleedMode = Literal["auto", "force_trim", "no_trim"]


@dataclass(frozen=True)
class DetectedSlot:
    """A single detected card bounding box on the 600 DPI template page."""

    index: int  # 0..6 (0 = top sideways, 1..3 = middle row L->R, 4..6 = bottom row L->R)
    x: int
    y: int
    w: int
    h: int

    @property
    def is_sideways(self) -> bool:
        return self.w > self.h

    @property
    def rect(self) -> tuple[int, int, int, int]:
        return (self.x, self.y, self.w, self.h)

    @property
    def label(self) -> str:
        if self.index == 0:
            return "Slot 1 (Top Sideways)"
        if 1 <= self.index <= 3:
            return f"Slot {self.index + 1} (Mid {self.index})"
        return f"Slot {self.index + 1} (Bot {self.index - 3})"


@dataclass
class CardItem:
    """Represents one slot entry in the user's deck (card image or empty placeholder)."""

    image_path: Optional[str] = None
    custom_back_path: Optional[str] = None
    bleed_mode: BleedMode = "auto"
    uid: str = field(default_factory=lambda: uuid.uuid4().hex[:10])

    @property
    def is_empty(self) -> bool:
        return not self.image_path

    @property
    def is_dfc(self) -> bool:
        return bool(self.custom_back_path)

    @property
    def display_name(self) -> str:
        if self.is_empty:
            return "(Empty Slot)"
        return Path(self.image_path).stem if self.image_path else "(Empty Slot)"

    def duplicate(self) -> "CardItem":
        return CardItem(
            image_path=self.image_path,
            custom_back_path=self.custom_back_path,
            bleed_mode=self.bleed_mode,
        )
