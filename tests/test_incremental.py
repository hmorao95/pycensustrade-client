"""This module tests :mod:`census_trade.incremental`: comparing a fresh pull with an extract."""

from __future__ import annotations  # For postponed evaluation of annotations

from typing import TYPE_CHECKING  # For imports needed only by the type checker

import pandas as pd  # For the text columns compared and the stored CSV
import pytest  # For parametrisation and raises

from census_trade.incremental import _differs  # For the column comparison under test
from tests.conftest import _client, _FakeResponse  # For a client with canned answers

if TYPE_CHECKING:
    from pathlib import Path  # For the temporary CSV path


def test_differs_blank_equals_missing() -> None:
    """This function checks that blank and missing text compare equal either way round; values do not."""
    fresh = pd.Series(["", None, "KG", "KG"], dtype=object)
    prior = pd.Series([None, "", "KG", "T"], dtype=object)
    assert _differs(fresh, prior).tolist() == [False, False, False, True]


def _pull(
    path: Path,
    extra: str,
    value: str,
    status: str | None,
    *,
    tidy: bool,
    month: str = "2024-01",
) -> pd.DataFrame:
    """This function runs ``update_csv`` on one made-up month whose ``extra`` variable is ``status``."""
    rows = [
        ["CTY_CODE", "GEN_VAL_MO", "GEN_QY1_MO", extra, "I_COMMODITY", "time"],
        ["5520", value, "5", status, "090111", month],
    ]
    client, _ = _client({("imports/hs", "*"): _FakeResponse(200, rows)})
    return client.update_csv(
        path,
        "imports/hs",
        variables=f"CTY_CODE,GEN_VAL_MO,GEN_QY1_MO,{extra}",
        commodity="090111",
        start=month,
        tidy=tidy,
    )


@pytest.mark.parametrize("tidy", [False, True])
@pytest.mark.parametrize(
    ("extra", "before", "after"),
    [
        ("LAST_UPDATE", "2024-03-07", "2024-06-06"),
        ("GEN_QY1_MO_FLAG", "-", None),
    ],
)
def test_revised_month_replaces_the_stored_one(
    tmp_path: Path, extra: str, before: str, after: str | None, *, tidy: bool
) -> None:
    """This function checks that a revision that also changes its update date or flag is stored once."""
    path = tmp_path / "coffee.csv"
    count = 2 if tidy else 1  # one row per measure in the tidy shape
    assert len(_pull(path, extra, "1000", before, tidy=tidy)) == count
    assert not _pull(path, extra, "1200", after, tidy=tidy).empty
    stored = pd.read_csv(path)
    assert len(stored) == count
    assert 1200 in set(stored["value" if tidy else "GEN_VAL_MO"])
    assert 1000 not in set(stored["value" if tidy else "GEN_VAL_MO"])
    # The same answer again changes nothing.
    written = path.read_bytes()
    assert _pull(path, extra, "1200", after, tidy=tidy).empty
    assert path.read_bytes() == written


@pytest.mark.parametrize("tidy", [False, True])
def test_status_change_alone(tmp_path: Path, *, tidy: bool) -> None:
    """This function checks that a changed flag is a revision and a changed ``LAST_UPDATE`` is not."""
    flags = tmp_path / "flags.csv"
    _pull(flags, "GEN_QY1_MO_FLAG", "1000", "-", tidy=tidy)
    assert not _pull(flags, "GEN_QY1_MO_FLAG", "1000", "A", tidy=tidy).empty
    dates = tmp_path / "dates.csv"
    _pull(dates, "LAST_UPDATE", "1000", "2024-03-07", tidy=tidy)
    assert _pull(dates, "LAST_UPDATE", "1000", "2024-06-06", tidy=tidy).empty


@pytest.mark.parametrize("tidy", [False, True])
def test_update_csv_refuses_a_file_with_repeated_rows(
    tmp_path: Path, *, tidy: bool
) -> None:
    """This function checks that a file holding two versions of a month raises and is left untouched."""
    path = tmp_path / "coffee.csv"
    _pull(path, "LAST_UPDATE", "1000", "2024-03-07", tidy=tidy)
    column = "last_update" if tidy else "LAST_UPDATE"
    stored = pd.read_csv(path, dtype=str)
    pd.concat([stored, stored.assign(**{column: "2024-06-06"})]).to_csv(
        path, index=False
    )
    before = path.read_bytes()
    # The repeated month need not be one of those fetched.
    with pytest.raises(ValueError, match="delete the file"):
        _pull(path, "LAST_UPDATE", "5", "2024-06-06", tidy=tidy, month="2024-02")
    assert path.read_bytes() == before
