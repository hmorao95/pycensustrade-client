"""This module tests :mod:`census_trade.incremental`: comparing a fresh pull with an extract."""

from __future__ import annotations  # For postponed evaluation of annotations

import pandas as pd  # For the text columns compared

from census_trade.incremental import _differs  # For the column comparison under test


def test_differs_blank_equals_missing() -> None:
    """This function checks that blank and missing text compare equal either way round; values do not."""
    fresh = pd.Series(["", None, "KG", "KG"], dtype=object)
    prior = pd.Series([None, "", "KG", "T"], dtype=object)
    assert _differs(fresh, prior).tolist() == [False, False, False, True]
