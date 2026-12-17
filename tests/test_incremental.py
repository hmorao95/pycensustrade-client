"""Tests for :mod:`census_trade.incremental`: comparing a fresh pull with an extract."""

from __future__ import annotations

import pandas as pd

from census_trade.incremental import _differs


def test_differs_blank_equals_missing() -> None:
    """Blank and missing text compare equal either way round; values do not."""
    fresh = pd.Series(["", None, "KG", "KG"], dtype=object)
    prior = pd.Series([None, "", "KG", "T"], dtype=object)
    assert _differs(fresh, prior).tolist() == [False, False, False, True]
