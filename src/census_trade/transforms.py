"""
This module provides public helpers that reshape a downloaded frame.

:func:`drop_aggregates` keeps individual partner countries and
:func:`add_freight_metrics` adds freight and unit-value measures to import
data. Pure helpers with no HTTP.
"""

from __future__ import annotations  # For postponed evaluation of annotations

from typing import TYPE_CHECKING  # For imports needed only by the type checker

if TYPE_CHECKING:
    import pandas as pd  # For the frame and column types


def drop_aggregates(frame: pd.DataFrame) -> pd.DataFrame:
    """
    This function keeps individual partner countries and drops group and total rows.

    The Census reports regional groupings (for example the European Union or
    "Pacific Rim Countries") and the all-country total alongside individual
    partners. Country codes are four digits not starting with ``0``; totals use
    ``-`` and groupings start with ``0`` or contain letters (such as ``1XXX``).

    Args:
        frame (pd.DataFrame): A frame with a ``CTY_CODE`` column.

    Returns:
        pd.DataFrame: The rows of individual countries only.

    Raises:
        KeyError: If the frame has no ``CTY_CODE`` column.
    """
    if "CTY_CODE" not in frame.columns:
        msg = "drop_aggregates needs a CTY_CODE column."
        raise KeyError(msg)
    code = frame["CTY_CODE"].astype(str)
    is_country = code.str.fullmatch(r"[1-9]\d{3}")
    return frame.loc[is_country].reset_index(drop=True)


def _ratio(numerator: pd.Series, denominator: pd.Series) -> pd.Series:
    """
    This function divides two columns, returning ``NaN`` where the denominator is not positive.

    Args:
        numerator (pd.Series): The numerator.
        denominator (pd.Series): The denominator.

    Returns:
        pd.Series: The element-wise ratio.
    """
    return numerator / denominator.where(denominator > 0)


def add_freight_metrics(frame: pd.DataFrame) -> pd.DataFrame:
    """
    This function adds freight and unit-value measures to import data.

    Census import charges are the freight and insurance from the foreign port to
    the first U.S. port, and the customs value excludes them, so it is close to
    the free-on-board value. Each measure is added only when the columns it needs
    are present:

    * ``vessel_fob_per_kg``: vessel customs value per kilogram;
    * ``vessel_cif_per_kg``: vessel value plus charges per kilogram;
    * ``vessel_charge_share``: vessel charges as a share of vessel value;
    * ``container_charge_per_kg``: containerized-vessel charges per kilogram;
    * ``container_charge_share``: containerized charges as a share of value;
    * ``container_value_share``: containerized value as a share of all value.

    Ratios are ``NaN`` where the denominator is zero.

    Args:
        frame (pd.DataFrame): Import data from :meth:`CensusTrade.get_data`.

    Returns:
        pd.DataFrame: A copy with the measures appended.
    """
    out = frame.copy()
    cols = set(out.columns)
    if {"VES_VAL_MO", "VES_WGT_MO"} <= cols:
        out["vessel_fob_per_kg"] = _ratio(out["VES_VAL_MO"], out["VES_WGT_MO"])
    if {"VES_VAL_MO", "VES_CHA_MO", "VES_WGT_MO"} <= cols:
        cif = out["VES_VAL_MO"] + out["VES_CHA_MO"]
        out["vessel_cif_per_kg"] = _ratio(cif, out["VES_WGT_MO"])
        out["vessel_charge_share"] = _ratio(out["VES_CHA_MO"], out["VES_VAL_MO"])
    if {"CNT_CHA_MO", "CNT_WGT_MO"} <= cols:
        out["container_charge_per_kg"] = _ratio(out["CNT_CHA_MO"], out["CNT_WGT_MO"])
    if {"CNT_CHA_MO", "CNT_VAL_MO"} <= cols:
        out["container_charge_share"] = _ratio(out["CNT_CHA_MO"], out["CNT_VAL_MO"])
    if {"CNT_VAL_MO", "GEN_VAL_MO"} <= cols:
        out["container_value_share"] = _ratio(out["CNT_VAL_MO"], out["GEN_VAL_MO"])
    return out
