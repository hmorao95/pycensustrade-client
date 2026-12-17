"""Tests for :mod:`census_trade.transforms`: ``drop_aggregates`` and ``add_freight_metrics``."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pandas as pd
import pytest

from census_trade import add_freight_metrics, drop_aggregates
from tests.conftest import _DATA_ROUTES, _client

if TYPE_CHECKING:
    from pathlib import Path


# --------------------------------------------------------------------------- #
# Transformations
# --------------------------------------------------------------------------- #
def test_drop_aggregates() -> None:
    """Totals, groupings and lettered regions are dropped; countries kept."""
    frame = pd.DataFrame({"CTY_CODE": ["-", "0003", "1XXX", "1220", "5520"]})
    assert list(drop_aggregates(frame)["CTY_CODE"]) == ["1220", "5520"]
    with pytest.raises(KeyError, match="CTY_CODE"):
        drop_aggregates(pd.DataFrame({"x": [1]}))


def test_add_freight_metrics(tmp_path: Path) -> None:
    """Freight measures are computed, with NaN where weight is zero."""
    ct, _ = _client(_DATA_ROUTES)
    frame = add_freight_metrics(ct.get_data("imports/hs", start="2024-01"))
    viet = frame[frame["CTY_CODE"] == "5520"].iloc[0]
    assert viet["vessel_fob_per_kg"] == pytest.approx(2000 / 400)
    assert viet["vessel_cif_per_kg"] == pytest.approx((2000 + 40) / 400)
    assert viet["vessel_charge_share"] == pytest.approx(40 / 2000)
    assert viet["container_charge_per_kg"] == pytest.approx(20 / 200)
    assert viet["container_charge_share"] == pytest.approx(20 / 1000)
    assert viet["container_value_share"] == pytest.approx(1000 / 2000)
    zero = add_freight_metrics(pd.DataFrame({"CNT_CHA_MO": [5.0], "CNT_WGT_MO": [0.0]}))
    assert zero["container_charge_per_kg"].isna().all()
    assert "vessel_fob_per_kg" not in zero.columns
