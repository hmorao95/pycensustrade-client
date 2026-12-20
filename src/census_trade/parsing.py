"""
This module turns the API's array-of-arrays payload into typed pandas (or polars) frames.

Pure helpers with no HTTP.
"""

from __future__ import annotations  # For postponed evaluation of annotations

from typing import TYPE_CHECKING  # For imports needed only by the type checker

import pandas as pd  # For building typed frames
from wrapkit.frames import as_polars  # For the lazy polars conversion

if TYPE_CHECKING:
    import polars as pl  # For the polars return type


# Numeric fields end in one of these suffixes (monthly and year-to-date values).
_NUMERIC_SUFFIXES = ("_MO", "_YR")

# Distribution name, for the hint when the optional polars extra is missing.
_DIST_NAME = "pycensustrade-client"


def _rows_to_frame(rows: list[list[str]]) -> pd.DataFrame:
    """
    This function turns the API's array-of-arrays payload into a DataFrame.

    The first row is the header. A variable that is both requested and used as a
    predicate (for example ``I_COMMODITY``) appears twice; the duplicate column
    is dropped.

    Args:
        rows (list[list[str]]): The decoded payload, header first.

    Returns:
        pd.DataFrame: One row per record, columns named by the header.
    """
    if not rows:
        return pd.DataFrame()
    frame = pd.DataFrame(rows[1:], columns=rows[0])
    return frame.loc[:, ~frame.columns.duplicated()]


def _tidy(frame: pd.DataFrame) -> pd.DataFrame:
    """
    This function converts numeric columns and adds a parsed ``date`` column.

    Columns ending in ``_MO`` or ``_YR`` become numbers (non-numeric markers
    become ``NaN``); the ``time`` label (``YYYY-MM``) is parsed into a ``date``
    column at the start of the month. Rows are sorted by date and partner code.

    Args:
        frame (pd.DataFrame): The raw string frame from :func:`_rows_to_frame`.

    Returns:
        pd.DataFrame: The tidied frame.
    """
    if frame.empty:
        return frame
    out = frame.copy()
    for column in out.columns:
        if str(column).endswith(_NUMERIC_SUFFIXES):
            out[column] = pd.to_numeric(out[column], errors="coerce")
    if "time" in out.columns:
        out.insert(0, "date", pd.to_datetime(out["time"], format="%Y-%m"))
        keys = ["date", "CTY_CODE"] if "CTY_CODE" in out.columns else ["date"]
        out = out.sort_values(keys, kind="stable").reset_index(drop=True)
    return out


def _as_polars(frame: pd.DataFrame) -> pl.DataFrame:
    """
    This function converts a result to a polars DataFrame (``as_polars=True``).

    polars is an optional extra, imported only when asked for; without it, the
    ``ImportError`` names the ``polars`` extra to install.

    Args:
        frame (pd.DataFrame): The pandas result.

    Returns:
        pl.DataFrame: The same rows and columns in polars.
    """
    return as_polars(frame, _DIST_NAME)
