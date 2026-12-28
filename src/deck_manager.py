"""Sheet-based deck manager supporting partial sheets, multi-card selection, and FOIL grouping."""

from __future__ import annotations

from typing import Iterable, Optional, Sequence

from .models import CARDS_PER_SHEET, CardItem, DeckSheet

SlotCoord = tuple[int, int]  # (sheet_index, slot_index 0..6)


class DeckManager:
    """Manages an ordered list of independent 7-slot DeckSheets.

    Unlike a flat card list, sheets are independent: you can have a partial 3-card FOIL
    sheet alongside full 7-card standard sheets, move selected cards onto their own new
    sheet (or new FOIL sheet), or pair multiple selected cards into an existing sheet.
    """

    def __init__(self, sheets: Optional[list[DeckSheet]] = None) -> None:
        self.sheets: list[DeckSheet] = sheets if sheets else [DeckSheet()]

    @property
    def sheet_count(self) -> int:
        return len(self.sheets)

    def ensure_non_empty(self) -> None:
        if not self.sheets:
            self.sheets.append(DeckSheet())

    def get_card(self, coord: SlotCoord) -> Optional[CardItem]:
        s_idx, slot_idx = coord
        if 0 <= s_idx < len(self.sheets) and 0 <= slot_idx < CARDS_PER_SHEET:
            return self.sheets[s_idx].slots[slot_idx]
        return None

    def set_card(self, coord: SlotCoord, card: Optional[CardItem]) -> None:
        s_idx, slot_idx = coord
        if 0 <= s_idx < len(self.sheets) and 0 <= slot_idx < CARDS_PER_SHEET:
            self.sheets[s_idx].slots[slot_idx] = card

    def all_non_empty_coords(self) -> list[SlotCoord]:
        out: list[SlotCoord] = []
        for s_idx, sheet in enumerate(self.sheets):
            for slot_idx, card in enumerate(sheet.slots):
                if card is not None and not card.is_empty:
                    out.append((s_idx, slot_idx))
        return out

    def total_cards(self) -> int:
        return sum(s.card_count for s in self.sheets)

    def total_dfc(self) -> int:
        return sum(
            1
            for s in self.sheets
            for c in s.slots
            if c is not None and not c.is_empty and c.is_dfc
        )

    def foil_sheet_indices(self) -> list[int]:
        return [i for i, s in enumerate(self.sheets) if s.is_foil]

    def clear(self) -> None:
        self.sheets = [DeckSheet()]

    def add_sheet(self, is_foil: bool = False, index: Optional[int] = None) -> int:
        sheet = DeckSheet(is_foil=is_foil)
        if index is None or index >= len(self.sheets):
            self.sheets.append(sheet)
            return len(self.sheets) - 1
        idx = max(0, index)
        self.sheets.insert(idx, sheet)
        return idx

    def remove_sheet(self, sheet_idx: int) -> bool:
        if not (0 <= sheet_idx < len(self.sheets)):
            return False
        if len(self.sheets) == 1:
            self.sheets[0] = DeckSheet()
            return True
        self.sheets.pop(sheet_idx)
        return True

    def remove_empty_sheets(self) -> int:
        """Remove completely empty sheets (keeping at least 1 sheet). Returns count removed."""
        before = len(self.sheets)
        non_empty = [s for s in self.sheets if not s.is_completely_empty]
        self.sheets = non_empty if non_empty else [DeckSheet()]
        return max(0, before - len(self.sheets))

    def append_cards(self, cards: Sequence[CardItem], replace: bool = False) -> list[SlotCoord]:
        """Append cards into open slots on the last non-foil sheet (or new sheets as needed)."""
        if replace:
            self.sheets = []

        placed: list[SlotCoord] = []
        for card in cards:
            if not self.sheets:
                self.sheets.append(DeckSheet())
            target_sheet = self.sheets[-1]
            empty_idx = target_sheet.first_empty_slot()
            if empty_idx is None:
                target_sheet = DeckSheet()
                self.sheets.append(target_sheet)
                empty_idx = 0
            target_sheet.slots[empty_idx] = card
            placed.append((len(self.sheets) - 1, empty_idx))

        self.ensure_non_empty()
        return placed

    def toggle_sheet_foil(self, sheet_idx: int) -> bool:
        if 0 <= sheet_idx < len(self.sheets):
            self.sheets[sheet_idx].is_foil = not self.sheets[sheet_idx].is_foil
            return self.sheets[sheet_idx].is_foil
        return False

    def swap_slots(self, a: SlotCoord, b: SlotCoord) -> bool:
        """Swap the contents of two slots (within the same sheet or across sheets)."""
        if a == b:
            return False
        if not (0 <= a[0] < len(self.sheets) and 0 <= b[0] < len(self.sheets)):
            return False
        if not (0 <= a[1] < CARDS_PER_SHEET and 0 <= b[1] < CARDS_PER_SHEET):
            return False
        ca = self.sheets[a[0]].slots[a[1]]
        cb = self.sheets[b[0]].slots[b[1]]
        self.sheets[a[0]].slots[a[1]] = cb
        self.sheets[b[0]].slots[b[1]] = ca
        return True

    def move_slot_step(self, coord: SlotCoord, delta: int) -> Optional[SlotCoord]:
        """Swap a slot with the adjacent slot (-1 earlier, +1 later), crossing sheet boundaries."""
        s_idx, slot_idx = coord
        linear = s_idx * CARDS_PER_SHEET + slot_idx
        new_linear = linear + delta
        max_linear = len(self.sheets) * CARDS_PER_SHEET - 1
        if not (0 <= new_linear <= max_linear):
            return None
        new_coord = (new_linear // CARDS_PER_SHEET, new_linear % CARDS_PER_SHEET)
        self.swap_slots(coord, new_coord)
        return new_coord

    def duplicate_slot(self, coord: SlotCoord) -> Optional[SlotCoord]:
        """Duplicate the card at coord into the nearest empty slot on the same sheet, or a new sheet."""
        card = self.get_card(coord)
        if card is None or card.is_empty:
            return None
        dup = card.duplicate()
        s_idx, _slot_idx = coord
        empty = self.sheets[s_idx].first_empty_slot()
        if empty is not None:
            self.sheets[s_idx].slots[empty] = dup
            return (s_idx, empty)
        # Insert a new sheet right after the current one (preserving FOIL flag!)
        new_s = self.add_sheet(is_foil=self.sheets[s_idx].is_foil, index=s_idx + 1)
        self.sheets[new_s].slots[0] = dup
        return (new_s, 0)

    def remove_coords(self, coords: Iterable[SlotCoord], compact_empty_sheets: bool = False) -> None:
        """Clear the specified slots (leaving other sheets intact)."""
        for s_idx, slot_idx in coords:
            if 0 <= s_idx < len(self.sheets) and 0 <= slot_idx < CARDS_PER_SHEET:
                self.sheets[s_idx].slots[slot_idx] = None
        if compact_empty_sheets:
            self.remove_empty_sheets()

    def move_cards_to_new_sheet(
        self,
        coords: Sequence[SlotCoord],
        is_foil: bool = False,
        remove_now_empty_sources: bool = True,
    ) -> list[SlotCoord]:
        """Extract 1 or more selected cards and place them together on their own new sheet(s).

        If > 7 cards are selected, spills cleanly onto additional new sheets with the same is_foil flag.
        Returns the new SlotCoords of the moved cards.
        """
        ordered = sorted(set(coords))
        extracted: list[CardItem] = []
        for s_idx, slot_idx in ordered:
            card = self.get_card((s_idx, slot_idx))
            if card is not None and not card.is_empty:
                extracted.append(card)
                self.sheets[s_idx].slots[slot_idx] = None

        if not extracted:
            return []

        new_coords: list[SlotCoord] = []
        # Create new sheet(s) at the end
        for chunk_start in range(0, len(extracted), CARDS_PER_SHEET):
            chunk = extracted[chunk_start : chunk_start + CARDS_PER_SHEET]
            new_s_idx = self.add_sheet(is_foil=is_foil)
            for slot_i, card in enumerate(chunk):
                self.sheets[new_s_idx].slots[slot_i] = card
                new_coords.append((new_s_idx, slot_i))

        if remove_now_empty_sources:
            # Keep track of newly created sheet UIDs so we return accurate indices after pruning
            new_uids = {self.sheets[s].uid for s, _ in new_coords}
            uid_to_slots: dict[str, list[int]] = {}
            for s, sl in new_coords:
                uid_to_slots.setdefault(self.sheets[s].uid, []).append(sl)
            self.remove_empty_sheets()
            remapped: list[SlotCoord] = []
            for s_idx, sheet in enumerate(self.sheets):
                if sheet.uid in new_uids:
                    for sl in uid_to_slots[sheet.uid]:
                        remapped.append((s_idx, sl))
            return remapped

        return new_coords

    def move_cards_to_existing_sheet(
        self,
        coords: Sequence[SlotCoord],
        target_sheet_idx: int,
        remove_now_empty_sources: bool = True,
    ) -> list[SlotCoord]:
        """Pair 1 or more selected cards into open slots on target_sheet_idx.

        If target_sheet_idx fills up, remaining cards spill onto a new sheet inserted
        immediately after target_sheet_idx (inheriting its FOIL status).
        """
        if not (0 <= target_sheet_idx < len(self.sheets)):
            return []

        target_uid = self.sheets[target_sheet_idx].uid
        target_is_foil = self.sheets[target_sheet_idx].is_foil

        ordered = sorted(set(coords))
        extracted: list[CardItem] = []
        for s_idx, slot_idx in ordered:
            # Skip cards already on target_sheet_idx
            if s_idx == target_sheet_idx:
                continue
            card = self.get_card((s_idx, slot_idx))
            if card is not None and not card.is_empty:
                extracted.append(card)
                self.sheets[s_idx].slots[slot_idx] = None

        if not extracted:
            return []

        placed_by_uid: list[tuple[str, int]] = []
        curr_sheet_idx = target_sheet_idx

        for card in extracted:
            empty_slot = self.sheets[curr_sheet_idx].first_empty_slot()
            if empty_slot is None:
                curr_sheet_idx = self.add_sheet(is_foil=target_is_foil, index=curr_sheet_idx + 1)
                empty_slot = 0
            self.sheets[curr_sheet_idx].slots[empty_slot] = card
            placed_by_uid.append((self.sheets[curr_sheet_idx].uid, empty_slot))

        if remove_now_empty_sources:
            self.remove_empty_sheets()

        uid_to_idx = {s.uid: i for i, s in enumerate(self.sheets)}
        return [(uid_to_idx[uid], sl) for uid, sl in placed_by_uid if uid in uid_to_idx]
