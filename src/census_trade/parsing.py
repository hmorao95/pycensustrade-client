"""
This module turns the API's array-of-arrays payload into typed pandas (or polars) frames.

Pure helpers with no HTTP.
"""

from __future__ import annotations  # For postponed evaluation of annotations

import re  # For spotting quantity columns
from typing import TYPE_CHECKING  # For imports needed only by the type checker

import pandas as pd  # For building typed frames
from wrapkit.frames import as_polars  # For the lazy polars conversion

if TYPE_CHECKING:
    from collections.abc import Sequence  # For the flag list's type

    import polars as pl  # For the polars return type


# Numeric fields end in one of these suffixes (monthly and year-to-date values).
_NUMERIC_SUFFIXES = ("_MO", "_YR")

# The quantities of the HS endpoints (GEN_QY1_MO, CON_QY2_YR, QTY_1_MO...). The
# API sends "0" both for a true zero and for a quantity it does not have, and
# tells them apart only in the variable <quantity>_FLAG: "M" marks a missing
# value, a blank a true zero (Guide to International Trade Datasets, "Missing
# Value Flags").
_QUANTITY = re.compile(r"(?:(?:GEN|CON)_QY[12]|QTY_[12])_(?:MO|YR)")
_MISSING = "M"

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


def _quantity_flags(names: Sequence[str]) -> list[str]:
    """
    This function lists the missing-value flags of the quantities among some variables.

    Args:
        names (Sequence[str]): Variable names.

    Returns:
        list[str]: ``<quantity>_FLAG`` for each quantity, in order.
    """
    return [f"{n}_FLAG" for n in dict.fromkeys(names) if _QUANTITY.fullmatch(n)]


def _blank_missing_quantities(
    frame: pd.DataFrame, added: Sequence[str]
) -> pd.DataFrame:
    """
    This function makes the quantities that the API marks as missing missing values.

    Args:
        frame (pd.DataFrame): The raw string frame, with the flag columns.
        added (Sequence[str]): The flags that were requested for this purpose
            only; their columns are dropped.

    Returns:
        pd.DataFrame: The rows, with no value where the flag is ``M``. A zero
        without that flag is kept.
    """
    out = frame.copy()
    for flag in _quantity_flags([str(c) for c in frame.columns]):
        if flag in frame.columns:
            mark = frame[flag].astype("string").str.strip()
            quantity = flag.removesuffix("_FLAG")
            out[quantity] = out[quantity].mask((mark == _MISSING).fillna(value=False))
    return out.drop(columns=[c for c in added if c in out.columns])


def _rows_split_by_flags(frame: pd.DataFrame, added: Sequence[str]) -> int:
    """
    This function counts the rows that only a flag to be dropped tells from another row.

    The guide to the API lists the variables that break its records down, and
    the flags are not among them, so there should be none. If the API did
    split a row by its flag, the parts would look like the same row twice.

    Args:
        frame (pd.DataFrame): The raw string frame, with the flag columns.
        added (Sequence[str]): The flags that will be dropped.

    Returns:
        int: How many rows more there are than codes and months, counting rows
        that agree in the flags as well once.
    """
    flags = [c for c in added if c in frame.columns]
    codes = [
        str(c)
        for c in frame.columns
        if not str(c).endswith((*_NUMERIC_SUFFIXES, "_FLAG"))
    ]
    if not flags or not codes:
        return 0
    text = frame[[*codes, *flags]].fillna("")
    return int((~text.duplicated()).sum() - (~text.duplicated(codes)).sum())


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
