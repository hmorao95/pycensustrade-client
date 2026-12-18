"""
This module handles month parsing and the yearly split of a ``time`` range.

Pure helpers with no HTTP: they validate ``YYYY-MM`` months (or bare years)
and cut a range into the calendar-year spans the clients request one by one.
"""

from __future__ import annotations  # For postponed evaluation of annotations

import re  # For validating month, quarter and year bounds

import pandas as pd  # For monthly periods


def _month(value: str | int, *, end: bool = False) -> pd.Period:
    """
    This function parses a month, quarter or year bound into a monthly period.

    A bound names a period and both ends of a range are inclusive. ``YYYY-MM``
    is that month. A coarser bound (``YYYY`` or ``YYYY-Qn``) stands for its
    first month as a start and for its last month as an end, so ``end="2024"``
    covers the whole of 2024 (through 2024-12) and ``end="2024-Q2"`` runs
    through 2024-06. An integer year (python-fire turns ``--end 2024`` into one)
    is read like the string.

    Args:
        value (str | int): A bound such as ``"2024-03"``, ``"2024-Q1"`` or
            ``"2024"``.
        end (bool): Whether the bound ends a range (last month of the period)
            rather than starts one (first month).

    Returns:
        pd.Period: The month as a monthly :class:`pandas.Period`.

    Raises:
        ValueError: If the value is not ``YYYY-MM``, ``YYYY-Qn`` or ``YYYY``.
    """
    # Only plain integers are years; bool is an int subclass but never a year.
    text = (
        str(value) if isinstance(value, int) and not isinstance(value, bool) else value
    )
    # pandas parses many free-form strings ("May 2024"); insist on our formats.
    if isinstance(text, str):
        if re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", text):
            return pd.Period(text, freq="M")
        if re.fullmatch(r"\d{4}(-Q[1-4])?", text, flags=re.IGNORECASE):
            # The period's first or last month, depending on which end it bounds.
            span = pd.Period(text.upper(), freq="Q" if "-" in text else "Y")
            return span.asfreq("M", how="end" if end else "start")
    msg = f"Expected a month as YYYY-MM (or YYYY-Qn, YYYY), got {value!r}."
    raise ValueError(msg)


def _time_chunks(start: str | int, end: str | int) -> list[str]:
    """
    This function splits a month range into calendar-year ``time`` predicates.

    Long ranges are requested one calendar year at a time, which keeps each
    response small.

    Args:
        start (str | int): First month, ``YYYY-MM``; a year or quarter starts
            at its first month (see :func:`_month`).
        end (str | int): Last month, ``YYYY-MM`` (inclusive); a year or
            quarter runs through its last month.

    Returns:
        list[str]: ``time`` predicate values of the form ``"from A to B"``.

    Raises:
        ValueError: If ``end`` is before ``start``.
    """
    first, last = _month(start), _month(end, end=True)
    if last < first:
        msg = f"end ({end}) is before start ({start})."
        raise ValueError(msg)
    chunks = []
    for year in range(first.year, last.year + 1):
        lo = max(first, pd.Period(year=year, month=1, freq="M"))
        hi = min(last, pd.Period(year=year, month=12, freq="M"))
        chunks.append(f"from {lo} to {hi}")
    return chunks
