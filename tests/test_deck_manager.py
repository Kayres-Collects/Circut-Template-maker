"""Tests for DeckManager independent partial sheets, multi-card pairing, and FOIL grouping (6/sheet)."""

from __future__ import annotations

from src.deck_manager import DeckManager
from src.models import CardItem


def _cards(n: int) -> list[CardItem]:
    return [CardItem(image_path=f"/fake/card_{i:02d}.png") for i in range(1, n + 1)]


def test_move_selected_cards_to_new_foil_sheet_preserves_partial_sheets() -> None:
    dm = DeckManager()
    dm.append_cards(_cards(9), replace=True)
    # Sheet 0 has 6 cards, Sheet 1 has 3 cards
    assert dm.sheet_count == 2
    assert dm.sheets[0].card_count == 6
    assert dm.sheets[1].card_count == 3

    moved = dm.move_cards_to_new_sheet([(0, 1), (0, 4), (1, 0)], is_foil=True)
    assert len(moved) == 3
    assert dm.sheet_count == 3
    assert dm.sheets[0].card_count == 4
    assert dm.sheets[1].card_count == 2
    assert dm.sheets[2].card_count == 3
    assert dm.sheets[2].is_foil is True
    assert dm.foil_sheet_indices() == [2]


def test_pair_additional_cards_into_existing_partial_foil_sheet() -> None:
    dm = DeckManager()
    dm.append_cards(_cards(9), replace=True)
    dm.move_cards_to_new_sheet([(0, 0), (0, 1), (0, 2)], is_foil=True)
    assert dm.sheets[2].card_count == 3
    assert dm.sheets[2].is_foil is True

    paired = dm.move_cards_to_existing_sheet([(1, 0), (1, 1)], target_sheet_idx=2)
    assert len(paired) == 2
    assert all(s == 2 for s, _sl in paired)
    assert dm.sheets[2].card_count == 5
    assert dm.sheets[2].is_foil is True
    assert dm.sheets[1].card_count == 1


def test_pairing_overflow_spills_into_new_sheet_inheriting_foil_flag() -> None:
    dm = DeckManager()
    dm.append_cards(_cards(10), replace=True)
    # Put 4 cards on a new FOIL sheet (Sheet 2)
    dm.move_cards_to_new_sheet([(0, 0), (0, 1), (0, 2), (0, 3)], is_foil=True)
    assert dm.sheets[2].card_count == 4

    # Pair 4 more cards into Sheet 2 -> 2 fill Sheet 2 (to 6/6), 2 spill onto a new FOIL sheet!
    paired = dm.move_cards_to_existing_sheet([(1, 0), (1, 1), (1, 2), (1, 3)], target_sheet_idx=2)
    assert len(paired) == 4
    assert dm.sheet_count == 3  # Sheet 1 became empty and was pruned!
    assert dm.sheets[1].card_count == 6
    assert dm.sheets[1].is_foil is True
    assert dm.sheets[2].card_count == 2
    assert dm.sheets[2].is_foil is True
    assert dm.total_cards() == 10


def test_swap_and_duplicate_respect_sheet_boundaries() -> None:
    dm = DeckManager()
    dm.append_cards(_cards(6), replace=True)
    assert dm.sheet_count == 1

    new_coord = dm.duplicate_slot((0, 0))
    assert new_coord == (1, 0)
    assert dm.sheet_count == 2
    assert dm.total_cards() == 7

    swapped = dm.move_slot_step((1, 0), -1)
    assert swapped == (0, 5)
