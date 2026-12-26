"""
This module handles incremental CSV updates: comparing a fresh pull with an existing extract.

Pure helpers with no HTTP: they pick the row key, the compared columns and
the sort order, read the existing CSV and select new or revised rows.
:meth:`census_trade.CensusTrade.update_csv` hands the merge and the write to
wrapkit's ``update_frame``.
"""

from __future__ import annotations  # For postponed evaluation of annotations

from pathlib import Path  # For the CSV paths
from typing import TYPE_CHECKING  # For imports needed only by the type checker

import pandas as pd  # For reading, comparing and merging frames
from wrapkit.incremental import SchemaChangeError  # For a file with other columns

from census_trade.tidy import (
    _is_label,  # For spotting label columns
    _is_measure,  # For spotting measure columns
    _is_unit,  # For spotting unit columns
)

if TYPE_CHECKING:
    from collections.abc import Sequence  # For the key column argument type


# --------------------------------------------------------------------------- #
# Incremental updates
# --------------------------------------------------------------------------- #
def _is_tidy(frame: pd.DataFrame) -> bool:
    """
    This function tells whether a frame has the ``tidy=True`` shape.

    Args:
        frame (pd.DataFrame): A result.

    Returns:
        bool: ``True`` when it starts with ``date`` and ends with ``variable``,
        ``value`` and ``unit``.
    """
    columns = [str(c) for c in frame.columns]
    return columns[:1] == ["date"] and columns[-3:] == ["variable", "value", "unit"]


def _is_flag(column: object) -> bool:
    """
    This function tells whether a column flags a measure (``GEN_QY1_MO_FLAG``: ``M`` for missing).

    Args:
        column (object): A column name, in either shape's spelling.

    Returns:
        bool: ``True`` for names ending in ``_FLAG`` or ``_flag``.
    """
    return str(column).upper().endswith("_FLAG")


def _is_status(column: object) -> bool:
    """
    This function tells whether a column describes a row's data rather than identifying the row.

    ``LAST_UPDATE`` and the flags can change when Census revises a month, so
    as part of the key they would make the revised row a second row.

    Args:
        column (object): A column name, in either shape's spelling.

    Returns:
        bool: ``True`` for ``LAST_UPDATE`` and the flag columns.
    """
    return str(column).upper() == "LAST_UPDATE" or _is_flag(column)


def _row_key_columns(frame: pd.DataFrame) -> list[str]:
    """
    This function returns the columns that identify a row for an upsert.

    Every column that is not a value, a unit, a label or a status
    (``LAST_UPDATE`` and the ``*_FLAG`` variables): in the default shape
    that is ``time`` and the code columns (``CTY_CODE``, the commodity code,
    ``COMM_LVL``, predicates), the parsed ``date`` being derived from ``time``;
    in the tidy shape the dimension codes, ``variable`` and ``date``. Labels
    (``CTY_NAME``, descriptions) are left out, so a renamed country does not
    duplicate its rows.

    Args:
        frame (pd.DataFrame): A result.

    Returns:
        list[str]: The key columns.
    """
    if _is_tidy(frame):
        return [
            str(c)
            for c in frame.columns
            if str(c) not in {"value", "unit"}
            and not str(c).endswith("_name")
            and not _is_status(c)
        ]
    return [
        str(c)
        for c in frame.columns
        if str(c) != "date"
        and not _is_measure(c)
        and not _is_unit(c)
        and not _is_label(c)
        and not _is_status(c)
    ]


def _compared_columns(frame: pd.DataFrame) -> list[str]:
    """
    This function returns the columns whose change marks a row as revised.

    A new ``LAST_UPDATE`` alone, like a new label, is not a revision.

    Args:
        frame (pd.DataFrame): A result.

    Returns:
        list[str]: ``value`` and ``unit`` in the tidy shape, the measures and
        unit columns in the default one, then the flags in both.
    """
    flags = [str(c) for c in frame.columns if _is_flag(c)]
    if _is_tidy(frame):
        return ["value", "unit", *flags]
    measures = [str(c) for c in frame.columns if _is_measure(c) or _is_unit(c)]
    return [*measures, *flags]


def _row_keys(frame: pd.DataFrame, columns: Sequence[str]) -> pd.Series:
    """
    This function renders each row's key as one comparable string.

    Codes are compared as text and dates as ISO timestamps, so a fresh pull
    and a CSV round trip produce the same keys.

    Args:
        frame (pd.DataFrame): The rows.
        columns (Sequence[str]): The key columns.

    Returns:
        pd.Series: One string per row, on ``frame``'s index.
    """
    key = pd.Series("", index=frame.index, dtype="string")
    for column in columns:
        if column not in frame.columns:
            part = pd.Series("", index=frame.index, dtype="string")
        elif column == "date":
            when = pd.to_datetime(frame[column])
            part = when.dt.strftime("%Y-%m-%dT%H:%M:%S").astype("string")
        else:
            part = frame[column].astype("string").str.strip()
        # The unit separator cannot occur in a code, so keys cannot collide.
        key = key + "\x1f" + part.fillna("")
    return key


def _differs(fresh: pd.Series, prior: pd.Series) -> pd.Series:
    """
    This function compares two aligned columns, counting two missing values as equal.

    In text columns a blank also equals a missing value: the API sends an
    empty ``UNIT_QY1`` as ``""``, which reads back from the stored CSV as
    missing.

    Args:
        fresh (pd.Series): The freshly fetched values.
        prior (pd.Series): The stored values, on the same index.

    Returns:
        pd.Series: ``True`` where they differ.
    """
    numeric = pd.api.types.is_numeric_dtype
    if numeric(fresh) or numeric(prior):
        a = pd.to_numeric(fresh, errors="coerce").astype("float64")
        b = pd.to_numeric(prior, errors="coerce").astype("float64")
        return ~((a == b) | (a.isna() & b.isna()))
    a_text = fresh.astype("string").fillna("")
    b_text = prior.astype("string").fillna("")
    return ~(a_text == b_text).astype(bool)


def _check_unique_keys(fresh: pd.DataFrame) -> None:
    """
    This function refuses a fetched frame whose rows do not each have their own key.

    The upsert keys a row on its code columns (see :func:`_row_key_columns`).
    A query whose variables leave out a code that tells its rows apart (the
    commodity code on a query by level only, say) would have its rows merged
    into one, so it is refused before anything is written.

    Args:
        fresh (pd.DataFrame): The rows just fetched.

    Raises:
        ValueError: If two rows share a key.
    """
    keys = _row_key_columns(fresh)
    duplicated = _row_keys(fresh, keys).duplicated()
    if duplicated.any():
        msg = (
            f"{int(duplicated.sum())} fetched rows share a key ({', '.join(keys)}) "
            "with another row, so updating would merge them; request the code "
            "variable that tells them apart (such as the endpoint's commodity code)"
        )
        raise ValueError(msg)


def _series_levels(frame: pd.DataFrame, series: Sequence[str]) -> pd.DataFrame:
    """
    This function lists the classification levels that each series of a tidy frame is stored with.

    Args:
        frame (pd.DataFrame): Tidy rows.
        series (Sequence[str]): The columns that identify a series: the row
            key without ``date`` and ``commodity_level``.

    Returns:
        pd.DataFrame: One row per series and level: ``series`` (its key),
        ``code`` and ``level`` (``""`` where the row has none). Rows without a
        commodity code are left out, as nothing tells whether two of them are
        the same series.
    """
    rows = frame[[*series, "commodity_level"]].drop_duplicates()
    code = rows["commodity_code"].astype("string").str.strip().fillna("")
    level = rows["commodity_level"].astype("string").str.strip().fillna("")
    out = pd.DataFrame(
        {"series": _row_keys(rows, series), "code": code, "level": level}
    )
    return out[(code != "").to_numpy()]


def _check_levels(held: pd.DataFrame, fresh: pd.DataFrame, name: str) -> None:
    """
    This function refuses tidy rows of one series with and without its classification level.

    The API returns ``COMM_LVL`` only when it is a filter (``level``) or a
    requested variable. The tidy shape keeps the column either way, blank when
    the query did not have it, so the same observation fetched once with and
    once without it has two keys and would be stored twice.

    Args:
        held (pd.DataFrame): The rows held.
        fresh (pd.DataFrame): The rows just fetched.
        name (str): What the message calls the rows held.

    Raises:
        ValueError: If a series held has its level in some rows only, or if
            the fetched rows of a series have one and the held ones do not, or
            the reverse.
    """
    key = _row_key_columns(fresh)
    if not (_is_tidy(held) and _is_tidy(fresh) and set(key) <= set(held.columns)):
        return
    series = [c for c in key if c not in {"date", "commodity_level"}]
    stored, asked = _series_levels(held, series), _series_levels(fresh, series)
    given = stored[stored["level"] != ""]
    blank = stored[stored["level"] == ""]
    mixed = given[given["series"].isin(blank["series"])]
    if not mixed.empty:
        msg = (
            f"{name} holds commodity {_some(mixed['code'])} both with and without "
            "a commodity_level, left by updates once with and once without level, "
            "so it can hold the same observation twice. Fetch the whole period "
            "again with the same level on every run (for a CSV: delete the file "
            "and run update_csv)"
        )
        raise ValueError(msg)
    lost = given[given["series"].isin(asked.loc[asked["level"] == "", "series"])]
    gained = asked[(asked["level"] != "") & asked["series"].isin(blank["series"])]
    if not lost.empty:
        msg = (
            f"{name} holds commodity {_some(lost['code'])} with a commodity_level "
            "and the rows just fetched have none, so each observation would be "
            f"held twice; pass level as before ({_some(lost['level'])})"
        )
        raise ValueError(msg)
    if not gained.empty:
        msg = (
            f"{name} holds commodity {_some(gained['code'])} without a "
            "commodity_level and the rows just fetched have one "
            f"({_some(gained['level'])}), so each observation would be held "
            "twice; leave out level (and COMM_LVL in variables), as before"
        )
        raise ValueError(msg)


def _some(values: pd.Series) -> str:
    """
    This function names the first few distinct values of a column for a message.

    Args:
        values (pd.Series): Text values.

    Returns:
        str: Up to three of them, with ``...`` when there are more.
    """
    names = [str(v) for v in values.unique()]
    return ", ".join([*names[:3], *(["..."] if names[3:] else [])])


def _check_stored(path: Path, fresh: pd.DataFrame) -> None:
    """
    This function refuses a stored CSV that the fetched rows cannot update.

    A file with other columns comes from another query. The key of its rows is
    then not the fetched rows' key, so the columns are compared first.

    Earlier versions keyed rows on ``LAST_UPDATE`` and the flags too, and so
    stored a revised row next to the one it replaced. The update would keep
    the last of them, which outside the months just fetched need not be the
    current one.

    Args:
        path (Path): The CSV; one that is missing, empty or without rows
            passes, and so does one with other columns when nothing was
            fetched.
        fresh (pd.DataFrame): The rows just fetched, for the shape.

    Raises:
        SchemaChangeError: If the file has other columns than ``fresh``.
        ValueError: If two stored rows share a key, or as
            :func:`_check_levels` does.
    """
    if not _holds_rows(path):
        return
    stored = _read_existing(path, fresh)
    more = [str(c) for c in stored.columns if c not in fresh.columns]
    fewer = [str(c) for c in fresh.columns if c not in stored.columns]
    if more or fewer:
        if fresh.empty:
            return
        differences = " and ".join(
            f"{verb} {', '.join(columns)}"
            for verb, columns in (("also holds", more), ("lacks", fewer))
            if columns
        )
        msg = (
            f"{path} was made with another query: compared with the rows just "
            f"fetched it {differences}. Pass the variables, level and predicates "
            "it was made with, or write to another file."
        )
        raise SchemaChangeError(msg)
    _check_levels(stored, fresh, str(path))
    keys = _row_key_columns(fresh)
    repeated = int(_row_keys(stored, keys).duplicated().sum())
    if repeated:
        msg = (
            f"{path} holds {repeated} rows that repeat the key ({', '.join(keys)}) "
            "of another row (earlier versions stored revisions of queries with "
            "LAST_UPDATE or a *_FLAG variable this way); delete the file and run "
            "update_csv again over the whole period"
        )
        raise ValueError(msg)


def _select_new(
    fresh: pd.DataFrame, existing: pd.DataFrame, *, include_revisions: bool = True
) -> pd.DataFrame:
    """
    This function returns the rows of ``fresh`` that are new, or revised, versus ``existing``.

    Args:
        fresh (pd.DataFrame): The rows just fetched.
        existing (pd.DataFrame): The rows already held.
        include_revisions (bool): Also return rows whose key is held but whose
            values changed.

    Returns:
        pd.DataFrame: The selected rows of ``fresh``, index reset.
    """
    if existing.empty:
        return fresh.reset_index(drop=True)
    keys = _row_key_columns(fresh)
    fresh_keys = _row_keys(fresh, keys).to_numpy()
    prior = existing.assign(_key=_row_keys(existing, keys).to_numpy())
    prior = prior.drop_duplicates("_key", keep="last").set_index("_key")
    held = pd.Series(fresh_keys).isin(prior.index).to_numpy()
    selected = ~held
    if include_revisions and held.any():
        # Line the held rows up with the fresh ones (unmatched rows read NaN).
        matched = prior.reindex(fresh_keys).reset_index(drop=True)
        for column in _compared_columns(fresh):
            if column in matched.columns:
                change = _differs(fresh[column].reset_index(drop=True), matched[column])
                selected |= held & change.to_numpy()
    return fresh.loc[selected].reset_index(drop=True)


def _holds_rows(path: Path) -> bool:
    """
    This function tells whether a stored CSV holds any row.

    Args:
        path (Path): The CSV.

    Returns:
        bool: ``False`` for a missing file, an empty one and one that holds a
        header only (what a query without rows leaves).
    """
    if not path.exists() or path.stat().st_size == 0:
        return False
    return not pd.read_csv(path, nrows=1, dtype=str).empty


def _check_shape(path: Path, fresh: pd.DataFrame) -> None:
    """
    This function refuses a stored CSV in the other shape than the fresh rows.

    Args:
        path (Path): The CSV; one that is missing, empty or without rows
            passes.
        fresh (pd.DataFrame): The rows just fetched, for the shape.

    Raises:
        ValueError: If the file is in the other shape than ``fresh`` (a tidy
            file updated without ``tidy=True``, or the reverse): merging the
            two would collapse the stored rows and rewrite the file.
    """
    if not _holds_rows(path):
        return
    stored_tidy = _is_tidy(pd.read_csv(path, nrows=0))
    if stored_tidy != _is_tidy(fresh):
        shape = "tidy" if stored_tidy else "default"
        flag = "with" if stored_tidy else "without"
        msg = f"{path} holds a {shape} extract; update it {flag} tidy=True"
        raise ValueError(msg)


def _number_columns(frame: pd.DataFrame) -> list[str]:
    """
    This function returns the columns read back as numbers from a stored CSV.

    Args:
        frame (pd.DataFrame): A result or the stored rows.

    Returns:
        list[str]: The measures, or ``value`` in the tidy shape.
    """
    return [str(c) for c in frame.columns if _is_measure(c) or c == "value"]


def _sort_columns(fresh: pd.DataFrame) -> list[str]:
    """
    This function returns the order of a stored extract's rows.

    Like :meth:`CensusTrade.get_data`'s: by date and then the codes (partner
    first) in the default shape, by the dimensions and then the date in the
    tidy shape.

    Args:
        fresh (pd.DataFrame): The rows just fetched.

    Returns:
        list[str]: The sort columns.
    """
    keys = _row_key_columns(fresh)
    if _is_tidy(fresh):
        return [*(k for k in keys if k != "date"), "date"]
    return ["date", *keys] if "date" in fresh.columns else keys


def _read_existing(path: Path, fresh: pd.DataFrame) -> pd.DataFrame:
    """
    This function reads a CSV written by :meth:`CensusTrade.update_csv` with the right types.

    Every column is read as text, so codes keep their leading zeros
    (``CTY_CODE`` ``"0003"``, commodity ``"090111"``); then the measures (or
    ``value``) become numbers and ``date`` is parsed.

    Args:
        path (Path): The CSV.
        fresh (pd.DataFrame): The rows just fetched, for the shape.

    Returns:
        pd.DataFrame: The rows held; empty (with ``fresh``'s columns) if the
        file is missing, empty or without rows. A file in the other shape than
        ``fresh`` raises ``ValueError`` (see :func:`_check_shape`).
    """
    if not _holds_rows(path):
        return fresh.iloc[0:0]
    _check_shape(path, fresh)
    # Only a blank cell is missing, so codes such as "NA" or "NULL" stay text.
    frame = pd.read_csv(path, dtype=str, keep_default_na=False, na_values=[""])
    for column in _number_columns(frame):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    if "date" in frame.columns:
        frame["date"] = pd.to_datetime(frame["date"]).astype("datetime64[ns]")
    return frame


def _coerce_existing(
    existing: pd.DataFrame | str | Path, fresh: pd.DataFrame
) -> pd.DataFrame:
    """
    This function normalises what is already held (a frame or a CSV path) into a frame.

    Args:
        existing (pd.DataFrame | str | Path): The prior rows or a CSV path.
        fresh (pd.DataFrame): The rows just fetched, for the shape.

    Returns:
        pd.DataFrame: A copy of the prior rows.
    """
    if isinstance(existing, (str, Path)):
        return _read_existing(Path(existing), fresh)
    return existing.copy()
