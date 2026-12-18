"""This module tests :mod:`census_trade.periods`: month parsing and the yearly split."""

from __future__ import annotations  # For postponed evaluation of annotations

import pytest  # For parametrisation and raises

from census_trade.periods import _month, _time_chunks  # For the parser and yearly split


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def test_time_chunks_split_by_calendar_year() -> None:
    """This function checks that a range is split at year boundaries; one month gives one chunk."""
    assert _time_chunks("2023-11", "2025-02") == [
        "from 2023-11 to 2023-12",
        "from 2024-01 to 2024-12",
        "from 2025-01 to 2025-02",
    ]
    assert _time_chunks("2024-05", "2024-05") == ["from 2024-05 to 2024-05"]


def test_time_chunks_reject_bad_input() -> None:
    """This function checks that reversed ranges and malformed months fail loudly."""
    with pytest.raises(ValueError, match="before start"):
        _time_chunks("2024-05", "2024-01")
    with pytest.raises(ValueError, match="YYYY-MM"):
        _time_chunks("May 2024", "2024-06")


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        # A year, quarter or month end covers the whole period.
        ("2023-11", "2024", ["from 2023-11 to 2023-12", "from 2024-01 to 2024-12"]),
        ("2024-01", "2024-Q2", ["from 2024-01 to 2024-06"]),
        ("2024-01", "2024-q1", ["from 2024-01 to 2024-03"]),
        ("2024-01", "2024-05", ["from 2024-01 to 2024-05"]),
        # A year or quarter start is the period's first month.
        ("2024", "2024-03", ["from 2024-01 to 2024-03"]),
        ("2024-Q3", "2024-12", ["from 2024-07 to 2024-12"]),
        # python-fire hands a bare year over as an int.
        (2023, 2023, ["from 2023-01 to 2023-12"]),
    ],
)
def test_time_chunks_bounds_are_whole_periods(
    start: str | int, end: str | int, expected: list[str]
) -> None:
    """This function checks that coarse bounds start at the period's first month and end at its last."""
    assert _time_chunks(start, end) == expected


@pytest.mark.parametrize("value", ["2024-13", "2024-Q5", "24", "2024-03-15", True])
def test_month_rejects_other_formats(value: str | bool) -> None:
    """This function checks that days, bad months/quarters and booleans are not accepted as bounds."""
    with pytest.raises(ValueError, match="YYYY-MM"):
        _month(value)
