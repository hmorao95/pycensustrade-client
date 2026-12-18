"""This module tests :mod:`census_trade.parsing`: turning the payload into a frame."""

from __future__ import annotations  # For postponed evaluation of annotations

from census_trade.parsing import _rows_to_frame  # For the payload conversion under test
from tests.conftest import _ROWS_2024  # For the canned 2024 payload


def test_rows_to_frame_drops_duplicate_columns() -> None:
    """This function checks that a variable requested and used as a predicate appears once."""
    frame = _rows_to_frame(_ROWS_2024)
    assert list(frame.columns).count("I_COMMODITY") == 1
    assert _rows_to_frame([]).empty
