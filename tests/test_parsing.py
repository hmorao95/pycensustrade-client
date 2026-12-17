"""Tests for :mod:`census_trade.parsing`: turning the payload into a frame."""

from __future__ import annotations

from census_trade.parsing import _rows_to_frame
from tests.conftest import _ROWS_2024


def test_rows_to_frame_drops_duplicate_columns() -> None:
    """A variable requested and used as a predicate appears once."""
    frame = _rows_to_frame(_ROWS_2024)
    assert list(frame.columns).count("I_COMMODITY") == 1
    assert _rows_to_frame([]).empty
