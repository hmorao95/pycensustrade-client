"""
This module builds the tidy (``tidy=True``) shape: one row per date, dimensions and measure.

Pure helpers with no HTTP.
"""

from __future__ import annotations  # For postponed evaluation of annotations

from typing import TYPE_CHECKING, Any  # For type-only imports and loose dtypes

import pandas as pd  # For reshaping and typing the tidy frame

from census_trade.endpoints import _ENDPOINTS  # For each endpoint's code variable
from census_trade.parsing import _NUMERIC_SUFFIXES  # For spotting numeric columns

if TYPE_CHECKING:
    from collections.abc import Hashable  # For the dtype mapping's key type


# The standard dimension columns of the tidy (``tidy=True``) frame, after
# ``date``; columns a query adds (such as a DISTRICT predicate) follow them,
# then ``variable``, ``value`` and ``unit``.
_TIDY_DIMS = (
    "flow",
    "classification",
    "commodity_level",
    "commodity_code",
    "commodity_name",
    "country_code",
    "country_name",
)


# --------------------------------------------------------------------------- #
# Tidy output
# --------------------------------------------------------------------------- #
def _is_measure(column: object) -> bool:
    """
    This function tells whether a column holds a measure (a monthly or year-to-date number).

    Args:
        column (object): A column name.

    Returns:
        bool: ``True`` for names ending in ``_MO`` or ``_YR``.
    """
    return str(column).endswith(_NUMERIC_SUFFIXES)


def _is_unit(column: object) -> bool:
    """
    This function tells whether a column names a quantity unit (``UNIT_QY1``, ``UNIT_QY2``).

    Args:
        column (object): A column name.

    Returns:
        bool: ``True`` for the unit columns.
    """
    return str(column).startswith("UNIT_QY")


def _is_label(column: object) -> bool:
    """
    This function tells whether a column is a label rather than a code.

    Args:
        column (object): A column name.

    Returns:
        bool: ``True`` for names ending in ``_NAME`` or ``DESC`` (``CTY_NAME``,
        ``I_COMMODITY_SDESC``...).
    """
    name = str(column)
    return name.endswith(("_NAME", "DESC"))


def _measure_unit(measure: str) -> str | None:
    """
    This function returns the unit of a measure, or the unit column that holds it.

    Values, charges, CIF values and duties are in US dollars, shipping weights
    in kilograms; the first and second quantities are in the row's
    ``UNIT_QY1`` / ``UNIT_QY2``.

    Args:
        measure (str): A measure id such as ``GEN_VAL_MO``.

    Returns:
        str | None: ``"USD"``, ``"kg"``, ``"UNIT_QY1"`` / ``"UNIT_QY2"`` (a
        column to read the unit from), or ``None`` when unknown.
    """
    parts = set(measure.split("_"))
    if parts & {"VAL", "CHA", "CIF", "DUT"}:
        return "USD"
    if "WGT" in parts:
        return "kg"
    for number in ("1", "2"):
        if {f"QY{number}", f"QTY{number}"} & parts or f"QTY_{number}_" in measure:
            return f"UNIT_QY{number}"
    return None


def _extra_dims(frame: pd.DataFrame, code_var: str) -> list[str]:
    """
    This function lists the identifying columns beyond the standard tidy dimensions.

    These are the code columns a query adds, such as a ``DISTRICT``
    predicate: every column that is not the date, a measure, a unit, a label
    or one of the columns the standard dimensions come from.

    Args:
        frame (pd.DataFrame): Rows from :meth:`CensusTrade.get_data`.
        code_var (str): The endpoint's classification column.

    Returns:
        list[str]: The source column names, in the frame's order.
    """
    standard = {"date", "time", "YEAR", "MONTH", "CTY_CODE", "COMM_LVL", code_var}
    return [
        str(c)
        for c in frame.columns
        if str(c) not in standard
        and not _is_measure(c)
        and not _is_unit(c)
        and not _is_label(c)
    ]


def _text_column(frame: pd.DataFrame, column: str) -> pd.Series:
    """
    This function returns a column as text, or an all-missing one if it is absent.

    Args:
        frame (pd.DataFrame): The rows (index reset).
        column (str): The source column.

    Returns:
        pd.Series: Strings with ``<NA>`` for missing values.
    """
    if column in frame.columns:
        return frame[column].astype("string")
    return pd.Series([pd.NA] * len(frame), dtype="string")


def _tidy_dimensions(
    frame: pd.DataFrame, endpoint: str
) -> tuple[pd.DataFrame, list[str]]:
    """
    This function builds the ``date`` and dimension columns of the tidy frame.

    Args:
        frame (pd.DataFrame): The rows, in the default shape (index reset).
        endpoint (str): The validated endpoint.

    Returns:
        tuple[pd.DataFrame, list[str]]: One row per input row with ``date`` and
        the dimensions, and the dimension names (``variable`` last).
    """
    flow, classification = endpoint.split("/")
    code_var = _ENDPOINTS[endpoint][0]
    rows = len(frame)

    desc = next(
        (f"{code_var}_{s}" for s in ("SDESC", "LDESC") if f"{code_var}_{s}" in frame),
        "",
    )
    base = pd.DataFrame(
        {"date": pd.to_datetime(frame["date"]).astype("datetime64[ns]")}
    )
    base["flow"] = pd.Series([flow] * rows, dtype="string")
    base["classification"] = pd.Series([classification] * rows, dtype="string")
    base["commodity_level"] = _text_column(frame, "COMM_LVL")
    base["commodity_code"] = _text_column(frame, code_var)
    base["commodity_name"] = _text_column(frame, desc)
    base["country_code"] = _text_column(frame, "CTY_CODE")
    base["country_name"] = _text_column(frame, "CTY_NAME")
    extras = _extra_dims(frame, code_var)
    for column in extras:
        base[column.lower()] = _text_column(frame, column)
    return base, [*_TIDY_DIMS, *(c.lower() for c in extras), "variable"]


def _to_tidy(frame: pd.DataFrame, endpoint: str) -> pd.DataFrame:
    """
    This function reshapes :meth:`CensusTrade.get_data` rows into the long ``tidy=True`` frame.

    The columns are ``date`` (first day of the month), the dimensions
    ``flow`` (``imports`` / ``exports``), ``classification`` (``hs``,
    ``naics``, ``enduse``), ``commodity_level`` (``COMM_LVL``),
    ``commodity_code`` (the endpoint's code variable), ``commodity_name``,
    ``country_code`` (``CTY_CODE``) and ``country_name``, then any further
    code columns the query added (lower-cased, e.g. ``district``),
    ``variable`` (the measure id, e.g. ``GEN_VAL_MO``), ``value``
    (``float64``) and ``unit`` (``USD`` for values, charges and duties, ``kg``
    for weights, the row's ``UNIT_QY1`` / ``UNIT_QY2`` for quantities, missing
    otherwise). A dimension the query did not return is all missing. Rows are
    sorted by the dimensions, then the date.

    Args:
        frame (pd.DataFrame): The rows, in the default shape.
        endpoint (str): The validated endpoint, e.g. ``"imports/hs"``.

    Returns:
        pd.DataFrame: The long frame, index reset.
    """
    frame = frame.reset_index(drop=True)
    rows = len(frame)
    base, dims = _tidy_dimensions(frame, endpoint)
    columns = ["date", *dims, "value", "unit"]
    parts = []
    for measure in (str(c) for c in frame.columns if _is_measure(c)):
        part = base.copy()
        part["variable"] = measure
        part["value"] = pd.to_numeric(frame[measure], errors="coerce")
        unit = _measure_unit(measure)
        units = (
            _text_column(frame, unit)
            if unit is not None and unit.startswith("UNIT_")
            else pd.Series([unit] * rows, dtype="string")
        )
        # A blank unit (the API sends "" where none applies) is missing.
        part["unit"] = units.mask(units.str.strip().str.len() == 0)
        parts.append(part)
    tidy = pd.concat(parts, ignore_index=True) if parts else base.iloc[0:0]
    tidy = tidy.reindex(columns=columns)
    dtypes: dict[Hashable, Any] = dict.fromkeys(columns, pd.StringDtype())
    dtypes |= {"date": "datetime64[ns]", "value": "float64"}
    tidy = tidy.astype(dtypes)
    order = [*(d for d in dims if not d.endswith("_name")), "date"]
    return tidy.sort_values(order, kind="stable").reset_index(drop=True)
