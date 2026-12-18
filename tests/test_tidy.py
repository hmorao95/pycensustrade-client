"""This module tests :mod:`census_trade.tidy`: the tidy shape's helpers."""

from __future__ import annotations  # For postponed evaluation of annotations

from census_trade.tidy import _measure_unit  # For the unit lookup under test


def test_measure_units() -> None:
    """This function checks that units follow the variable naming."""
    assert _measure_unit("GEN_CIF_MO") == "USD"
    assert _measure_unit("CAL_DUT_YR") == "USD"
    assert _measure_unit("AIR_WGT_MO") == "kg"
    assert _measure_unit("CON_QY2_MO") == "UNIT_QY2"
    assert _measure_unit("QTY_1_MO") == "UNIT_QY1"
    assert _measure_unit("OTHER_MO") is None
