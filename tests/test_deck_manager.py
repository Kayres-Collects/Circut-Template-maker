"""Tests for DeckManager independent partial sheets, multi-card pairing, and FOIL grouping."""

from __future__ import annotations

from pathlib import Path

from src.deck_manager import DeckManager
from src.models import CardItem


def _cards(n: int) -> list[CardItem]:
    return [CardItem(image_path=f"/fake/card_{i:02d}.png") for i in range(1, n + 1)]


def test_move_selected_cards_to_new_foil_sheet_preserves_partial_sheets() -> None:
    dm = DeckManager()
    dm.append_cards(_cards(10), replace=True)
    # Sheet 0 has 7 cards (1..7), Sheet 1 has 3 cards (8..10)
    assert dm.sheet_count == 2
    assert dm.sheets[0].card_count == 7
    assert dm.sheets[1].card_count == 3

    # Multi-select 3 cards across both sheets: (0, 1), (0, 5), (1, 0) -> move to a new FOIL sheet
    moved = dm.move_cards_to_new_sheet([(0, 1), (0, 5), (1, 0)], is_foil=True)
    assert len(moved) == 3
    assert dm.sheet_count == 3
    assert dm.sheets[0].card_count == 5  # Partial standard sheet preserved
    assert dm.sheets[1].card_count == 2  # Partial standard sheet preserved
    assert dm.sheets[2].card_count == 3  # New partial FOIL sheet
    assert dm.sheets[2].is_foil is True
    assert dm.foil_sheet_indices() == [2]


def test_pair_additional_cards_into_existing_partial_foil_sheet() -> None:
    dm = DeckManager()
    dm.append_cards(_cards(10), replace=True)
    dm.move_cards_to_new_sheet([(0, 0), (0, 1), (0, 2)], is_foil=True)
    # Now Sheet 2 is a 3-card FOIL sheet with 4 open slots
    assert dm.sheets[2].card_count == 3
    assert dm.sheets[2].is_foil is True

    # Pair 2 more cards from Sheet 1 into Sheet 2 (the FOIL sheet)
    paired = dm.move_cards_to_existing_sheet([(1, 0), (1, 1)], target_sheet_idx=2)
    assert len(paired) == 2
    assert all(s == 2 for s, _sl in paired)
    assert dm.sheets[2].card_count == 5
    assert dm.sheets[2].is_foil is True
    assert dm.sheets[1].card_count == 1


def test_pairing_overflow_spills_into_new_sheet_inheriting_foil_flag() -> None:
    dm = DeckManager()
    dm.append_cards(_cards(12), replace=True)
    # Put 5 cards on a new FOIL sheet (Sheet 2)
    dm.move_cards_to_new_sheet([(0, 0), (0, 1), (0, 2), (0, 3), (0, 4)], is_foil=True)
    assert dm.sheets[2].card_count == 5

    # Pair 4 more cards into Sheet 2 -> 2 fill Sheet 2 (to 7/7), 2 spill onto a new FOIL sheet!
    paired = dm.move_cards_to_existing_sheet([(1, 0), (1, 1), (1, 2), (1, 3)], target_sheet_idx=2)
    assert len(paired) == 4
    assert dm.sheet_count == 4
    assert dm.sheets[2].card_count == 7
    assert dm.sheets[2].is_foil is True
    assert dm.sheets[3].card_count == 2
    assert dm.sheets[3].is_foil is True  # Spillover sheet inherits FOIL flag!
    assert dm.total_cards() == 12


def test_swap_and_duplicate_respect_sheet_boundaries() -> None:
    dm = DeckManager()
    dm.append_cards(_cards(7), replace=True)
    assert dm.sheet_count == 1

    # Duplicate on a full 7-card sheet creates a new sheet right after
    new_coord = dm.duplicate_slot((0, 0))
    assert new_coord == (1, 0)
    assert dm.sheet_count == 2
    assert dm.total_cards() == 8

    # Move slot (1, 0) earlier by -1 swaps with (0, 6)
    swapped = dm.move_slot_step((1, 0), -1)
    assert swapped == (0, 6)
